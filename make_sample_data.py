"""Generates an illustrative dataset for Upsell Radar (made-up SaaS, made-up accounts).

    python make_sample_data.py            -> writes ./sample_data/*.csv  (Jan 2025 .. Sep 2026)

Seeded, so every run produces the same data. It deliberately includes the things a real
CRM export has: growing accounts, needs raised in meetings, typos, routine noise, needs
the customer later withdraws, requests for products already live, accounts at risk of leaving,
and a couple of bad rows.
"""
import csv, os, random

random.seed(7)
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "sample_data")
MONTHS = [f"{y}-{m:02d}" for y in (2025, 2026) for m in range(1, 13)][:21]   # 2025-01 .. 2026-09
CSMS = [f"CSM-{i:02d}" for i in range(1, 13)] + ["UNASSIGNED"]
N = 180

NOISE = [
    "Quarterly review; usage is steady and the team is happy.",
    "Walked through the dashboard with a new team member.",
    "The regional pricing test is still running; results look flat.",
    "They asked for an invoice copy and an updated billing contact.",
    "Reviewed the automation logs; nothing to change.",
    "Short call. Agreed to review again in two weeks.",
    "Their ops lead joined; went through last month's results.",
    "Discussed the roadmap and the next release.",
    "The support portal numbers look good; no changes needed.",
    "Checked the API limits after their traffic spike; all fine.",
]
NEEDS = {
    "Product E": [
        "They want to automate the weekly export and asked what it would take.",
        "Their team still does the reconciliation by hand and asked if we can automate it.",
        "Asked whether repetitive approval steps could run as a workflow.",
    ],
    "Product D": [
        "Asked for a page where their customers can check order status.",
        "Their support team is flooded with where-is-my-order tickets.",
        "They want customers to self-serve status questions instead of emailing support.",
    ],
    "Product A": [
        "They acquired a smaller brand and want it in a separate workspace.",
        "A new business unit is starting next quarter and they asked to add it.",
    ],
    "Product B": [
        "They open a warehouse in the Netherlands next quarter and asked about EU pricing.",
        "They are launching in Canada next quarter and asked how we can support it.",
        "Expanding to the UK in January; asked how local pricing would work.",
    ],
    "Product C": [
        "Their COO wants fewer manual reports and asked what we have on AI.",
        "Their CEO is pushing every vendor on AI and asked what we offer.",
    ],
}
CLOSE = {
    "Product C": "Their CFO decided against new AI tools this year.",
    "Product B": "The international expansion is on hold until next year.",
    "Product E": "They decided against automating it for now.",
}

def typo(s):
    """Swap two letters in one word, like a hurried note."""
    w = s.split(" ")
    i = random.randrange(len(w))
    if len(w[i]) > 4:
        j = random.randrange(1, len(w[i]) - 2)
        w[i] = w[i][:j] + w[i][j + 1] + w[i][j] + w[i][j + 2:]
    return " ".join(w)

def write(name, header, rows):
    with open(os.path.join(OUT, name), "w", newline="", encoding="utf-8") as fh:
        wr = csv.writer(fh)
        wr.writerow(header)
        wr.writerows(rows)

os.makedirs(OUT, exist_ok=True)
accounts, usage, billing, product, notes = [], [], [], [], []
ids = random.sample(range(1000, 9999), N)
for k in range(N):
    aid = f"AC-{ids[k]:04d}"
    csm = random.choices(CSMS, weights=[6, 5, 9, 4, 7, 3, 8, 5, 4, 3, 6, 5, 3])[0]
    base = random.randint(4_000, 120_000)              # monthly usage events
    growth = random.choice([0.0, 0.0, 0.0, 0.0, 0.005, 0.01, 0.01, 0.02, 0.035])  # monthly growth
    allowance = int(base * 12 * random.choice([0.7, 0.9, 1.0, 1.2, 1.5, 2.0]))
    plan = round(base * random.uniform(0.04, 0.09), -1)
    price_change = random.random() < 0.15                # plan fee changed recently
    rolling = random.random() < 0.18
    renewal = "" if random.random() < 0.12 else f"{random.choice([2026, 2027, 2027])}-{random.randint(1, 12):02d}-{random.randint(1, 28):02d}"
    if renewal and renewal < "2026-10-01":
        renewal = "2026-12-" + renewal[-2:]
    intl0 = random.choice([0.0, 0.005, 0.01, 0.02, 0.04])
    intl_rise = random.random() < 0.08
    slow = random.random() < 0.08
    multi_live = random.random() < 0.2
    auto_live = random.random() < 0.35
    portal_live = random.random() < 0.3
    accounts.append([aid, csm, renewal, "1" if rolling else ("0" if renewal else ""), allowance, int(multi_live)])
    for i, m in enumerate(MONTHS):
        u = int(base * (1 + growth) ** i * random.uniform(0.92, 1.08))
        share = intl0 + (0.012 * max(0, i - 14) if intl_rise else 0) + random.uniform(-0.002, 0.002)
        res = round(random.uniform(3.0, 4.6) if slow and i > 14 else random.uniform(0.8, 2.6), 1)
        usage.append([aid, m, u, f"{max(0, share):.3f}", res])
        fee = plan * (1.15 if price_change and i >= 18 else 1)
        over = round(random.choice([0, 0, 0, fee * 0.1]), 2)
        billing.append([aid, m, fee, over, round(fee + over, 2)])
        product.append([aid, m, int(auto_live), int(portal_live)])
    # meeting notes in 2026
    for _ in range(random.randint(0, 9)):
        mo = random.randint(1, 9)
        notes.append([aid, f"2026-{mo:02d}-{random.randint(1, 28):02d}", csm, random.choice(NOISE)])
    if random.random() < 0.28:
        offer = random.choice(list(NEEDS))
        s = random.choice(NEEDS[offer])
        s = typo(s) if random.random() < 0.3 else s
        mo = random.randint(1, 9)
        d = f"2026-{mo:02d}-{random.randint(1, 28):02d}"
        notes.append([aid, d, csm, f"{random.choice(NOISE)} {s}"])
        if offer in CLOSE and random.random() < 0.2 and mo < 9:
            notes.append([aid, f"2026-{mo + 1:02d}-{random.randint(1, 28):02d}", csm, CLOSE[offer]])

# renewal odds from the CRM (own random stream, so the rest of the data stays the same)
odds_rng = random.Random(11)
for row in accounts:
    row.append(odds_rng.choices([10, 30, 50, 70, 90], weights=[1, 2, 3, 8, 6])[0])
# a few accounts whose usage is sliding: down every month for the last 4 months
for row in odds_rng.sample(accounts, 4):
    rows = [u for u in usage if u[0] == row[0]]
    for k, u in enumerate(rows[-4:], 1):
        u[2] = int(rows[-5][2] * (1 - 0.06 * k))

# two bad rows, so the validation has something to catch
usage.append(["AC-12", "2026-09", "abc", "0.01", "1.2"])
billing.append([accounts[0][0], "2026-9", "100", "0", "100"])
notes.sort(key=lambda r: r[1])

write("accounts.csv", ["account_id", "csm_code", "renewal_date", "renewal_date_rolling",
                       "contract_usage_per_year", "multi_region_live", "renewal_odds"], accounts)
write("usage_monthly.csv", ["account_id", "month", "usage_events", "intl_share", "avg_resolution_days"], usage)
write("billing_monthly.csv", ["account_id", "month", "plan_mrr", "usage_mrr", "total_mrr"], billing)
write("product_monthly.csv", ["account_id", "month", "automation_live", "portal_live"], product)
write("meeting_notes.csv", ["account_id", "meeting_date", "csm_code", "note"], notes)
print(f"wrote {OUT}: {N} accounts, {len(usage)} usage rows, {len(notes)} notes")
