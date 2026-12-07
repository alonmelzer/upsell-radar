# Upsell Radar

**Proactive upsell: every month, each CSM gets their top 5 opportunities in their inbox, already open as deals in HubSpot, with the evidence for each one.**

A Python engine, built with **Claude Code** as my AI coding agent. It reads monthly account data and CSM meeting notes, **skips accounts at risk of leaving**, checks every other account against six upsell offers, and picks the **top 5 per CSM**. It **creates the deals in HubSpot automatically** and emails each CSM their list, with a link to every deal. A rerun never creates a duplicate.

Built by [Alon Melzer](https://www.linkedin.com/in/alon-melzer/) · Portfolio: [alonmelzer.github.io](https://alonmelzer.github.io)

## One run on the sample data
**180 accounts → 35 at risk (no upsell) → 82 opportunities → 61 deals created**, 21 queued for next month, 13 CSM emails. Under a second offline. Run it again: **0 new deals**.

![Sample CSM email](images/email.png)
*A sample CSM email (evidence shortened for readability). Product A, B and C stand in for the real offers.*

## How it works
| # | Step | What happens |
|---|---|---|
| 1 | Intake | Reads 5 CSVs: accounts (with renewal odds), usage, billing, products owned, meeting notes. Broken records are skipped and listed. |
| 2 | At risk? | Renewal odds of 30% or less, or usage down 3 months in a row → **no upsell**. The CSM sees the account under "save it first". |
| 3 | Find | Six offer rules read the numbers and the meeting notes. Every deal keeps its evidence: the numbers, or the customer's exact words with the date. |
| 4 | Check | Already has that product → no deal. Notes are read in date order and the latest one counts: a request followed by "not now" is closed. |
| 5 | Rank | Yearly value, in full mid-contract and at half near renewal, capped at one year of the current fee. Top 5 per CSM; the rest wait up to 3 months. |
| 6 | Deliver | Checks HubSpot first so nothing is created twice, creates the deals in one batch, emails each CSM. |

## Choosing the signals
A bad signal costs more than a missed one: **every false deal burns a CSM's time and trust in the list.**

| Signal type | Raises a deal when |
|---|---|
| **Usage tier upgrade** (numbers only) | Usage up 20%+ on last year, already over the contract, and the price unchanged for 6 months. All three, or no deal. |
| **Numbers or a request** (2 offers) | The customer asks for it, or the data shows the pain (slow support, growing sales abroad). |
| **Request only** (3 offers) | A clear request in a CSM meeting. The interest has to come from the customer. |

## Run it yourself
```
pip install -r requirements.txt
python upsell_radar.py --data sample_data --month 2026-09 --demo
```
Deals go to a local file and emails are saved as HTML in `runs/emails/`. Run it again: 0 new deals. `python upsell_radar.py --reset-state` starts over.

For HubSpot: copy `.env.example` to `.env`, add a private-app token and your pipeline and stage IDs, and run with `--dry-run` first (shows every deal and email, writes nothing).

## Repo contents
- `upsell_radar.py`: the engine (load, at-risk check, offer rules, scoring, HubSpot, email, run log)
- `make_sample_data.py`: builds the illustrative dataset in `sample_data/` (180 accounts, 21 months, notes with typos and noise)
- `images/email.png`: a sample CSM email
- `.env.example`: the settings a live run needs

**Not included, on purpose:** the original company, products, offers and data, API keys, pipeline IDs and any real email address.

---
I built it live in 2 hours from a RevOps brief: a real problem, a fixed clock. The company, products, offers and data are illustrative, to keep the original brief confidential; the build is real.
