#!/usr/bin/env python3
"""
Weekly reconciliation against the published ASIC company register.

The register is the ground truth: every company, every name, current and
historical. Its only fault is that the cut is six to eight days old when it
lands. This job pulls it, extracts every role-named vehicle in the window, and
compares that against what the daily sweep already had.

Anything in the register the daily sweep did not have is a MISS, and gets
recorded as one. That is what turns "nothing falls through the cracks" from a
claim into a measurement.
"""
from __future__ import annotations

import csv
import io
import json
import re
import sys
import urllib.request
import zipfile
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UA = __import__("os").environ.get("CONTACT_EMAIL","").strip()
UA = f"bidco-watch/1.0 (+{UA})" if UA else "bidco-watch/1.0"
CKAN = "https://data.gov.au/data/api/3/action/package_search?q=ASIC+company+register&rows=5"

sys.path.insert(0, str(ROOT))
from sweep import ROLE, BID, NOISE, stem_key, role_of, group  # noqa: E402

WINDOW_DAYS = int(__import__("os").environ.get("WEEKLY_WINDOW_DAYS", "180"))


def get(url, timeout=120):
    return urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout)


def find_zip() -> tuple[str, str, str]:
    """URL, filename, and the publisher's own last-modified stamp.

    That third value is what makes the schedule self-correcting. ASIC publishes
    shortly after midnight Sydney on a Tuesday, but "shortly after" is not a
    contract, and a job pinned to a clock either fires before the file lands or
    hours after it. Recording the stamp lets the workflow ask the only question
    that matters - is there a file here newer than the one we processed? - and
    stop caring what day or timezone it is.
    """
    d = json.load(get(CKAN, 60))
    for p in d["result"]["results"]:
        if "company" not in p["title"].lower():
            continue
        for r in p.get("resources", []):
            if (r.get("format") or "").upper() == "ZIP" and "company_" in (r.get("url") or ""):
                return (r["url"], r["url"].rsplit("/", 1)[-1],
                        r.get("last_modified") or r.get("metadata_modified") or "")
    raise RuntimeError("could not locate the company register ZIP on data.gov.au")


def main() -> int:
    url, fname, src_modified = find_zip()
    print(f"register: {fname}  published {src_modified or 'unknown'}")
    blob = get(url, 600).read()
    print(f"downloaded {len(blob)/1e6:.0f} MB")

    z = zipfile.ZipFile(io.BytesIO(blob))
    member = z.namelist()[0]
    since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=WINDOW_DAYS)

    by_acn: dict[str, dict] = {}
    renamed: list[dict] = []
    scanned = 0
    # The highest ACN anywhere in the published register. This is the honest
    # boundary of what the weekly file knows about, and therefore exactly where
    # the daily sweep has to take over. Tracked across every row, not just the
    # role-named ones, because a Bidco is not usually the newest company.
    max_acn = [0]
    with z.open(member) as f:
        rd = csv.DictReader(io.TextIOWrapper(f, encoding="utf-8-sig"), delimiter="\t")
        for r in rd:
            scanned += 1
            acn_any = (r.get("ACN") or "").strip()
            if acn_any.isdigit():
                max_acn[0] = max(max_acn[0], int(acn_any))
            reg = (r.get("Date of Registration") or "").strip()
            if not reg:
                continue
            try:
                d = datetime.strptime(reg, "%d/%m/%Y")
            except ValueError:
                continue
            if d < since:
                continue
            name = (r.get("Company Name") or "").strip()
            cur = (r.get("Current Name") or "").strip()
            if not (ROLE.search(name) or ROLE.search(cur)):
                continue
            acn = (r.get("ACN") or "").strip()
            if not acn.isdigit():
                continue
            is_current = (r.get("Current Name Indicator") or "").strip() == "Y"
            if is_current or acn not in by_acn:
                by_acn[acn] = {
                    "acn": acn, "name": name if is_current else cur or name,
                    "date": reg, "role": role_of(name if is_current else cur or name),
                    "state": (r.get("Previous State of Registration") or "").strip(),
                    "abn": bool((r.get("ABN") or "").strip()),
                    "status": (r.get("Status") or "").strip(),
                }
            if not is_current and cur:
                # A historical name row: the company was renamed into (or out of)
                # a role name. This is the shelf-company path, and the register is
                # the only place it is visible.
                renamed.append({"acn": acn, "was": name, "now": cur,
                                "since": (r.get("Current Name Start Date") or "").strip()})

    print(f"scanned {scanned:,} register rows -> {len(by_acn)} role-named vehicles "
          f"in the last {WINDOW_DAYS} days")

    # Same family rule as the daily sweep: two or more role-named companies sharing
    # a stem is a stack, with or without a Bidco among them. Over six months of the
    # register, 24 of 58 families carried no Bidco at all.
    counts = defaultdict(int)
    for e in by_acn.values():
        st = stem_key(e["name"])
        # Same rule as the sweep: stem length decides how a vehicle GROUPS, never
        # whether it counts. "RBC AUSTRALIA BIDCO" reduces to "RBC" and used to be
        # dropped here too, so a short-acronym family could never form a stack.
        if st and not NOISE.search(st):
            counts[st] += 1
    stack_has_bidco = defaultdict(bool)
    for e in by_acn.values():
        st = stem_key(e["name"])
        if counts.get(st, 0) >= 2 and BID.search(e["name"]):
            stack_has_bidco[st] = True

    entities = []
    for e in sorted(by_acn.values(),
                    key=lambda x: (datetime.strptime(x["date"], "%d/%m/%Y"), x["acn"]),
                    reverse=True):
        st = stem_key(e["name"])
        in_stack = counts.get(st, 0) >= 2
        entities.append({**e, "stem": st, "in_stack": in_stack,
                         "stack_has_bidco": bool(stack_has_bidco.get(st)),
                         "is_bidco": bool(BID.search(e["name"]))})

    # ---- reconciliation: what did the daily sweep already have?
    # The LEDGER is the comparison set, not daily.json.
    #
    # daily.json holds only what is still WAITING to appear in the register -
    # group() is handed `waiting`, and this job itself marks an entry in_register
    # once it turns up here. So the moment the sweep is proved right about a
    # company, that company leaves daily.json, and judging against daily.json then
    # counted it as a miss. Measured on 16 November: 90 of 99 reported misses were
    # companies the sweep had found first, and true recall was 92% against a
    # reported 14.7%. found.json only ever grows and is the honest record.
    seen_acns: set[str] = set()
    lp = DATA / "found.json"
    if lp.exists():
        try:
            seen_acns |= set(json.loads(lp.read_text()).keys())
        except Exception as ex:
            print(f"[recon] found.json unreadable ({ex}) - falling back to daily.json")
    dp = DATA / "daily.json"
    if dp.exists():
        dj = json.loads(dp.read_text())
        for st in dj.get("stacks", []):
            seen_acns |= {m["acn"] for m in st["members"]}
        seen_acns |= {m["acn"] for m in dj.get("singles", [])}
        seen_acns |= {m["acn"] for m in dj.get("role_only", [])}

    # Only judge the sweep on ground it actually covered.
    state = json.loads((DATA / "state.json").read_text()) if (DATA / "state.json").exists() else {}
    covered_lo = None
    hist = state.get("history") or []
    if hist:
        lows = [h["window"][0] for h in hist if h.get("window") and h["window"][0]]
        if lows:
            covered_lo = min(lows)

    judged = [e for e in entities if covered_lo and e["acn"] >= covered_lo]
    missed = [e for e in judged if e["acn"] not in seen_acns]
    recall = (1 - len(missed) / len(judged)) * 100 if judged else None

    out = {
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "dataset": fname, "source_modified": src_modified,
        "window_days": WINDOW_DAYS,
        "max_acn": f"{max_acn[0]:09d}" if max_acn[0] else "",
        "entities": entities,
        "bidcos": sum(1 for e in entities if e["is_bidco"]),
        "stacks": len({e["stem"] for e in entities if e["in_stack"]}),
        "stacks_without_bidco": len({e["stem"] for e in entities
                                     if e["in_stack"] and not e["stack_has_bidco"]}),
        "renamed": renamed,
        "reconciliation": {
            "covered_from_acn": covered_lo,
            "judged": len(judged),
            "found_by_daily": len(judged) - len(missed),
            "missed_by_daily": [{"acn": e["acn"], "name": e["name"], "date": e["date"]}
                                for e in missed],
            "recall_pct": round(recall, 1) if recall is not None else None,
        },
    }
    # ---- retire ledger entries that have now reached the published register.
    # A vehicle found by the daily sweep stays on the daily list until the weekly
    # register confirms it. This is the moment it crosses over: it stops being
    # "something only we have seen" and becomes part of the official record.
    lp = DATA / "found.json"
    if lp.exists():
        try:
            ledger = json.loads(lp.read_text())
        except Exception:
            ledger = {}
        reg = {e["acn"] for e in entities}
        crossed = []
        for acn, v in ledger.items():
            if acn in reg and not v.get("in_register"):
                v["in_register"] = True
                v["register_seen_utc"] = datetime.now(timezone.utc).isoformat(
                    timespec="seconds").replace("+00:00", "Z")
                crossed.append(v.get("name", acn))
        lp.write_text(json.dumps(ledger, indent=1, sort_keys=True))
        still = sum(1 for v in ledger.values() if not v.get("in_register"))
        print(f"ledger: {len(crossed)} crossed into the register, {still} still only "
              f"on the daily list")
        for n in crossed[:20]:
            print(f"   -> {n}")
        out["ledger_crossed"] = crossed
        out["ledger_waiting"] = still

        # Rebuild the daily page's groupings from the ledger as it now stands.
        #
        # daily.json's stacks/singles/role_only are produced by the SWEEP, from the
        # entries still waiting for the register. Flipping in_register above changes
        # that set, but nothing rewrote the lists, so a vehicle that had just crossed
        # into the register went on showing as an overnight find until the next sweep
        # hours later. That is how a stack registered on 25 November came to sit at
        # the top of the daily page on 1 December looking new - the migration had
        # happened in the ledger and the page had not been told.
        waiting = [v for v in ledger.values() if not v.get("in_register")]
        stacks, bidcos, other = group(waiting)
        dp = DATA / "daily.json"
        if dp.exists():
            try:
                dj = json.loads(dp.read_text())
            except Exception:
                dj = {}
            dj["stacks"], dj["singles"], dj["role_only"] = stacks, bidcos, other
            dp.write_text(json.dumps(dj, indent=1))
            print(f"daily page regrouped: {len(stacks)} stacks, {len(bidcos)} lone "
                  f"Bidcos, {len(other)} other role names still awaiting the register")

    DATA.mkdir(exist_ok=True)
    (DATA / "weekly.json").write_text(json.dumps(out, indent=1))
    with (DATA / "weekly_vehicles.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["name", "acn", "role", "date", "state",
                                          "abn", "status", "stem", "in_stack",
                                          "stack_has_bidco", "is_bidco"])
        w.writeheader()
        w.writerows(entities)

    print(f"{out['bidcos']} Bidcos · {len(renamed)} renames seen")
    print(f"register covers companies up to ACN {out['max_acn']}")
    if recall is not None:
        print(f"daily-sweep recall over covered ground: {recall:.1f}% "
              f"({len(missed)} missed of {len(judged)})")
        for m in missed[:20]:
            print(f"   MISSED  {m['acn']}  {m['name']}  {m['date']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
