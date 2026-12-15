"""Closed security PRs whose vulnerability a later merged bot PR fixed.

For each security PR closed without merging, and each advisory it would have fixed (counted
pairs), look for a bot PR (either bot, security or not) that
  1. is in the same repo, targets the same branch, and updates the same package (name compared
     without case),
  2. was merged after the closed PR was opened (so a newer PR that replaced it counts), and
  3. moves the package to a version the advisory no longer affects.
The first such merge is when the closed PR's vulnerability was fixed. Fixing any one of a PR's
advisories counts.

Only bot PRs are seen: manual fixes, removed dependencies and fixes after collection are missed,
so this is a lower bound on "fixed some other way". Versions are judged with the same local
snapshot of the GitHub Advisory Database the security step uses (data/advisory-database).
"""

from __future__ import annotations

import collections
import json
import sqlite3
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from pipeline import config as C  # noqa: E402
from pipeline.advisory_db import LocalAdvisories  # noqa: E402
from pipeline.parsing import parse_pr  # noqa: E402


def fixed_later(state_db: Path, repo_ids=None) -> pd.DataFrame:
    """One row per closed security PR: repo_id, pr_number, fixed_at (or NaT), fixed_by_pr.
    repo_ids: only look at these repos (e.g. the final repos being analysed). None = every repo
    in state.db, which is slow: it parses every merged bot PR in the database."""
    # SQL filter on repo_id; the ids are integers, so they are written into the query directly.
    only = "" if repo_ids is None else \
        " AND repo_id IN (%s)" % ",".join(str(int(i)) for i in set(repo_ids))
    db = sqlite3.connect("file:%s?mode=ro" % Path(state_db).as_posix(), uri=True)
    db.row_factory = sqlite3.Row
    lookup = LocalAdvisories.open(C.ADVISORY_DB, download=False)

    merged = collections.defaultdict(list)     # (repo, branch, package) -> [(merged_at, pr_number, update)]
    # Every query is read in full before working on it, so no read stays open on state.db.
    for r in db.execute("SELECT repo_id, pr_number, bot, merged_at, title, body, head_ref, base_ref, files "
                        "FROM bot_prs WHERE state = 'MERGED' AND merged_at IS NOT NULL" + only).fetchall():
        files = (json.loads(r["files"]) if r["files"] else None) or []   # stored as null when unknown
        for u in parse_pr(r["bot"], r["title"], r["body"], r["head_ref"] or "", files).updates:
            merged[(r["repo_id"], r["base_ref"], u.package.lower())].append(
                (r["merged_at"], r["pr_number"], u))

    pairs = collections.defaultdict(list)
    for p in db.execute("SELECT repo_id, pr_number, ecosystem, package, ghsa_id "
                        "FROM security_pairs WHERE counted" + only).fetchall():
        pairs[(p["repo_id"], p["pr_number"])].append(p)

    closed = db.execute("SELECT b.repo_id, b.pr_number, b.created_at, b.base_ref FROM bot_prs b "
                        "JOIN pr_security s USING (repo_id, pr_number) "
                        "WHERE b.state = 'CLOSED' AND s.is_security_pr" + only.replace("repo_id", "b.repo_id")).fetchall()
    rows = []
    for r in closed:
        best = None
        for p in pairs[(r["repo_id"], r["pr_number"])]:
            for when, number, u in merged[(r["repo_id"], r["base_ref"], p["package"].lower())]:
                if when <= r["created_at"] or (best and when >= best[0]):
                    continue
                still = {a["ghsa_id"] for a in lookup.affecting(p["ecosystem"], u.package,
                                                                 u.new_version)}
                if p["ghsa_id"] not in still:
                    best = (when, number)
        rows.append({"repo_id": r["repo_id"], "pr_number": r["pr_number"],
                     "fixed_at": best[0] if best else None,
                     "fixed_by_pr": best[1] if best else None})
    db.close()
    out = pd.DataFrame(rows, columns=["repo_id", "pr_number", "fixed_at", "fixed_by_pr"])
    out["fixed_at"] = pd.to_datetime(out["fixed_at"], utc=True)
    out["fixed_by_pr"] = out["fixed_by_pr"].astype("Int64")
    return out
