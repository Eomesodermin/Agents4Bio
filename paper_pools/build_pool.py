#!/usr/bin/env python3
"""Build a candidate paper pool for Agents4Bio from named PI labs.

Queries Europe PMC for open-access, full-text papers (with a PMCID) per PI, checks the PI's
affiliation on each paper to drop namesakes, records licence / type / author position / figure count,
and marks whether upstream Harlan144/Agents4Bio already has the paper (entered on main or in a PR).

Stdlib only. Read-only toward upstream (GitHub REST GETs, unauthenticated unless GITHUB_TOKEN is set).

    python3 paper_pools/build_pool.py                     # all PIs, writes paper_pools/<YYMMDD>_pi_pool.csv
    python3 paper_pools/build_pool.py --pi Wherry --no-figs
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest"
GH = "https://api.github.com/repos/Harlan144/Agents4Bio"
UA = "a4b-paper-pool/0.1"

# PI -> Europe PMC author query, affiliation regex that must match the PI's own affiliation on the paper.
PIS = {
    "Wherry": {
        "name": "E. John Wherry",
        "auth": 'AUTH:"Wherry EJ"',
        "aff": r"Pennsylvania|Penn\b|Philadelphia|Parker Institute",
    },
    "Kallies": {
        "name": "Axel Kallies",
        "auth": 'AUTH:"Kallies A"',
        "aff": r"Doherty|Melbourne|Walter and Eliza Hall|WEHI",
    },
    "Huntington": {
        "name": "Nicholas D. Huntington",
        "auth": 'AUTH:"Huntington ND"',
        "aff": r"Walter and Eliza Hall|WEHI|Monash|Melbourne|oNKo",
    },
    "Bald": {
        "name": "Tobias Bald",
        "auth": 'AUTH:"Bald T"',
        "aff": r"QIMR|Berghofer|Bonn|Brisbane|Queensland",
    },
    "Colonna": {
        "name": "Marco Colonna",
        "auth": 'AUTH:"Colonna M"',
        "aff": r"Washington University|St\.? ?Louis|WashU",
    },
    "Vivier": {
        "name": "Eric Vivier",
        "auth": 'AUTH:"Vivier E"',
        "aff": r"Marseille|CIML|Innate Pharma|Aix|APHM|Assistance Publique|Paris-Saclay|PACRI",
    },
}

RELEVANT = re.compile(
    r"\bNK\b|natural killer|innate lymphoid|\bILC|\bT[- ]cell|CD8|CD4|exhaust|MAIT|\bNKT|"
    r"tissue[- ]resident|\bTRM\b|gamma ?delta|γδ|cytotox|LCMV|chronic infection|thymus|thymic",
    re.IGNORECASE,
)


def get(url: str, as_json: bool = True, tries: int = 4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
            tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
            if tok and url.startswith("https://api.github.com"):
                req.add_header("Authorization", f"Bearer {tok}")
            with urllib.request.urlopen(req, timeout=60) as r:
                body = r.read()
            return json.loads(body) if as_json else body.decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            if i == tries - 1:
                raise
        except Exception:
            if i == tries - 1:
                raise
        time.sleep(2 * (i + 1))


def epmc_search(query: str):
    cursor, out = "*", []
    while True:
        q = urllib.parse.urlencode({"query": query, "resultType": "core", "format": "json",
                                    "pageSize": 1000, "cursorMark": cursor})
        d = get(f"{EPMC}/search?{q}")
        res = d.get("resultList", {}).get("result", [])
        out.extend(res)
        nxt = d.get("nextCursorMark")
        if not res or not nxt or nxt == cursor:
            return out
        cursor = nxt


def pi_position(rec: dict, last_name: str, aff_re: re.Pattern):
    """(position, affiliation_ok) for the PI on this record. position in first/last/middle/absent."""
    authors = (rec.get("authorList") or {}).get("author") or []
    idx = [i for i, a in enumerate(authors) if (a.get("lastName") or "").lower() == last_name.lower()]
    if not idx:
        return "absent", False
    i = idx[-1]
    a = authors[i]
    affs = [x.get("affiliation", "") for x in (a.get("authorAffiliationDetailsList") or {}).get("authorAffiliation", [])]
    aff_text = " ".join(affs) or (rec.get("affiliation") or "")
    ok = bool(aff_re.search(aff_text))
    # co-senior: within the last 3 authors counts as "senior"
    if i == len(authors) - 1:
        pos = "last"
    elif i >= len(authors) - 3:
        pos = "senior_near"
    elif i == 0:
        pos = "first"
    else:
        pos = "middle"
    return pos, ok


def paper_type(rec: dict) -> str:
    pts = [p.lower() for p in ((rec.get("pubTypeList") or {}).get("pubType") or [])]
    if any("review" in p for p in pts):
        return "review"
    if any(p in ("editorial", "comment", "letter", "news", "published erratum") for p in pts):
        return "other"
    return "research"


def fig_count(pmcid: str):
    xml = get(f"{EPMC}/{pmcid}/fullTextXML", as_json=False)
    if not xml:
        return ""
    # main figures only: <fig> outside supplementary-material
    body = re.sub(r"<supplementary-material.*?</supplementary-material>", "", xml, flags=re.S)
    return len(re.findall(r"<fig[\s>]", body))


def upstream_sets():
    """PMCIDs entered on upstream main, and PMCIDs referenced by PRs (open / merged / closed)."""
    entered, pr_state = set(), {}
    tree = get(f"{GH}/git/trees/main?recursive=1")
    if tree and isinstance(tree.get("tree"), list):
        for e in tree["tree"]:
            m = re.match(r"papers/PMC\d+/(PMC\d+)$", e.get("path", ""))
            if m and e.get("type") == "tree":
                entered.add(m.group(1))
        if tree.get("truncated"):
            print("warning: upstream tree truncated", file=sys.stderr)
    for page in range(1, 21):
        pulls = get(f"{GH}/pulls?state=all&per_page=100&page={page}")
        if not pulls:
            break
        for p in pulls:
            ids = set(re.findall(r"PMC\d+", (p.get("title") or "") + " " + ((p.get("head") or {}).get("ref") or "")))
            st = "merged" if p.get("merged_at") else p.get("state")
            if st == "open" and p.get("draft"):
                st = "open_draft"
            for i in ids:
                # keep the "strongest" state
                rank = {"merged": 3, "open": 2, "open_draft": 1, "closed": 0}
                if rank.get(st, 0) >= rank.get(pr_state.get(i), -1):
                    pr_state[i] = st
        if len(pulls) < 100:
            break
    return entered, pr_state


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--pi", action="append", help="limit to these PI keys")
    ap.add_argument("--since", type=int, default=2016)
    ap.add_argument("--no-figs", action="store_true")
    ap.add_argument("--no-upstream", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)

    keys = args.pi or list(PIS)
    stamp = dt.date.today().strftime("%y%m%d")
    out = args.out or os.path.join(os.path.dirname(os.path.abspath(__file__)), f"{stamp}_pi_pool.csv")

    entered, prs = (set(), {}) if args.no_upstream else upstream_sets()
    print(f"upstream: {len(entered)} entered, {len(prs)} PMCIDs in PRs", file=sys.stderr)

    rows, seen = [], {}
    for k in keys:
        pi = PIS[k]
        aff_re = re.compile(pi["aff"], re.IGNORECASE)
        q = (f'{pi["auth"]} AND OPEN_ACCESS:y AND IN_EPMC:y AND HAS_FT:y AND SRC:MED '
             f'AND PUB_YEAR:[{args.since} TO 2030]')
        recs = epmc_search(q)
        kept = 0
        for r in recs:
            pmcid = r.get("pmcid")
            if not pmcid:
                continue
            pos, ok = pi_position(r, k, aff_re)
            if not ok:  # namesake or no affiliation data
                continue
            text = " ".join([r.get("title") or "", r.get("abstractText") or "",
                             " ".join(((r.get("keywordList") or {}).get("keyword") or []))])
            lic = (r.get("license") or "").lower()
            row = {
                "pi": pi["name"], "pi_position": pos, "pmcid": pmcid, "pmid": r.get("pmid", ""),
                "doi": r.get("doi", ""), "year": r.get("pubYear", ""),
                "journal": ((r.get("journalInfo") or {}).get("journal") or {}).get("title", ""),
                "licence": lic or "none",
                "reuse_ok": "yes" if lic in ("cc by", "cc0") else "no",  # a4b reuse_licence(): only CC BY / CC0
                "type": paper_type(r),
                "relevant_nk_ilc_t": "yes" if RELEVANT.search(text) else "no",
                "figures": "", "cited_by": r.get("citedByCount", ""),
                "upstream": "entered" if pmcid in entered else (f"pr_{prs[pmcid]}" if pmcid in prs else "free"),
                "title": re.sub(r"<[^>]+>", "", r.get("title") or "").strip(),
            }
            if pmcid in seen:  # shared paper between two listed PIs
                seen[pmcid]["pi"] += f"; {pi['name']}"
                continue
            seen[pmcid] = row
            rows.append(row)
            kept += 1
        print(f"{k}: {len(recs)} hits, {kept} kept after affiliation check", file=sys.stderr)

    if not args.no_figs:
        for i, row in enumerate(rows):
            if row["type"] == "research" and row["pi_position"] in ("last", "senior_near", "first"):
                try:
                    row["figures"] = fig_count(row["pmcid"])
                except Exception as e:
                    row["figures"] = "err"
                time.sleep(0.15)
            if i % 25 == 0:
                print(f"figs {i}/{len(rows)}", file=sys.stderr)

    pos_rank = {"last": 0, "senior_near": 1, "first": 2, "middle": 3}
    rows.sort(key=lambda r: (r["pi"], pos_rank.get(r["pi_position"], 9), -int(r["year"] or 0)))
    cols = ["pi", "pi_position", "pmcid", "pmid", "doi", "year", "journal", "licence", "reuse_ok", "type",
            "relevant_nk_ilc_t", "figures", "cited_by", "upstream", "title"]
    with open(out, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(rows)
    print(f"wrote {len(rows)} rows -> {out}", file=sys.stderr)


if __name__ == "__main__":
    main()
