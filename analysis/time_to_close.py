"""How long bot PRs stay open, per repo and per advisory severity.

Usage:
    python3 analysis/time_to_close.py data/derived/<run>

Reads prs.csv and security_pairs.csv from the run folder, prints summary tables, and writes
them (plus a per-PR table) to <run>/analysis/.

Definitions:
- hours_to_close: pr_closed_at - pr_created_at, for merged PRs and PRs closed without merging.
- hours_to_merge: pr_merged_at - pr_created_at, for merged PRs only.
- Open PRs have no close time. They are counted in n_open but left out of the time
  statistics, so long-running open PRs make the medians look shorter than they really are.
- A PR's severity is the highest severity among its *counted* advisory pairs. Non-security
  PRs get severity "none".
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd

SEVERITY_ORDER = ["critical", "high", "medium", "low", "none"]


def load(run_dir: Path) -> pd.DataFrame:
    """One row per PR, with outcome, durations, and highest counted severity."""
    prs = pd.read_csv(run_dir / "prs.csv", dtype={"is_security_pr": str})
    pairs = pd.read_csv(run_dir / "security_pairs.csv", dtype={"counted": str})

    for col in ("pr_created_at", "pr_merged_at", "pr_closed_at"):
        prs[col] = pd.to_datetime(prs[col], utc=True)
    prs["is_security_pr"] = prs["is_security_pr"].str.lower() == "true"

    prs["outcome"] = prs["pr_state"].map({"MERGED": "merged", "CLOSED": "closed_unmerged", "OPEN": "open"})
    prs["hours_to_close"] = (prs["pr_closed_at"] - prs["pr_created_at"]).dt.total_seconds() / 3600
    prs["hours_to_merge"] = (prs["pr_merged_at"] - prs["pr_created_at"]).dt.total_seconds() / 3600

    counted = pairs[pairs["counted"].str.lower() == "true"].copy()
    rank = {s: i for i, s in enumerate(SEVERITY_ORDER)}
    counted["sev_rank"] = counted["severity"].str.lower().map(rank).fillna(rank["none"])
    worst = (counted.groupby(["repo", "pr_number"])["sev_rank"].min()
             .map(dict(enumerate(SEVERITY_ORDER))).rename("severity").reset_index())
    prs = prs.merge(worst, on=["repo", "pr_number"], how="left")
    prs["severity"] = pd.Categorical(prs["severity"].fillna("none"), SEVERITY_ORDER, ordered=True)
    return prs


def summarise(df: pd.DataFrame, by: list[str]) -> pd.DataFrame:
    g = df.groupby(by, observed=True)
    out = pd.DataFrame({
        "n_prs": g.size(),
        "n_merged": g["outcome"].apply(lambda s: (s == "merged").sum()),
        "n_closed_unmerged": g["outcome"].apply(lambda s: (s == "closed_unmerged").sum()),
        "n_open": g["outcome"].apply(lambda s: (s == "open").sum()),
        "median_hours_to_close": g["hours_to_close"].median(),
        "mean_hours_to_close": g["hours_to_close"].mean(),
        "median_hours_to_merge": g["hours_to_merge"].median(),
        "mean_hours_to_merge": g["hours_to_merge"].mean(),
    })
    out["merge_rate"] = out["n_merged"] / out["n_prs"]
    return out.round(2)


def severity_by_repo(df: pd.DataFrame) -> pd.DataFrame:
    """One row per repo, with n / median / mean hours to close for each severity side by side.

    The first row, ALL REPOS, pools every PR from every repo.
    """
    pooled = df.assign(repo="ALL REPOS")
    df = pd.concat([pooled, df])   # pooled rows first, so ALL REPOS is the top row
    df["repo"] = pd.Categorical(df["repo"], ["ALL REPOS"] + sorted(set(df["repo"]) - {"ALL REPOS"}), ordered=True)
    stats = (df.groupby(["repo", "severity"], observed=True)["hours_to_close"]
             .agg(n="size", median="median", mean="mean")
             .unstack("severity"))
    present = [s for s in SEVERITY_ORDER if s in stats.columns.get_level_values("severity")]
    stats = stats.reindex(columns=pd.MultiIndex.from_product([["n", "median", "mean"], present]))
    stats = stats.swaplevel(axis=1)[present]   # group columns by severity: critical n/median/mean, high ...
    stats.columns = [f"{sev}_{stat}" for sev, stat in stats.columns]
    n_cols = [c for c in stats.columns if c.endswith("_n")]
    stats[n_cols] = stats[n_cols].fillna(0).astype(int)
    return stats.round(2)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("run_dir", type=Path, help="a run folder, e.g. data/derived/20261209T010414Z_either")
    args = parser.parse_args()

    prs = load(args.run_dir)
    security = prs[prs["is_security_pr"]]
    tables = {
        "by_repo_security.csv": summarise(security, ["repo", "bot"]),
        "by_repo_all.csv": summarise(prs, ["repo", "bot", "is_security_pr"]),
        "by_severity.csv": summarise(prs, ["severity"]),
        "by_bot_severity.csv": summarise(prs, ["bot", "severity"]),
    }

    out_dir = args.run_dir / "analysis"
    out_dir.mkdir(exist_ok=True)
    cols = ["repo", "bot", "pr_number", "pr_url", "pr_title", "is_security_pr", "severity", "outcome",
            "pr_created_at", "pr_merged_at", "pr_closed_at", "hours_to_close", "hours_to_merge"]
    prs[cols].to_csv(out_dir / "pr_durations.csv", index=False)

    pd.set_option("display.width", 200)
    pd.set_option("display.max_columns", 20)
    show = ["n_prs", "n_merged", "n_closed_unmerged", "n_open", "median_hours_to_close", "median_hours_to_merge", "merge_rate"]
    for name, table in tables.items():
        table.to_csv(out_dir / name)
        print(f"\n== {name.removesuffix('.csv')} ==")
        print(table[show].to_string())

    wide = severity_by_repo(prs)
    wide.to_csv(out_dir / "by_repo_severity_wide.csv")
    print("\n== by_repo_severity_wide (hours to close; n = PRs, median/mean exclude open PRs) ==")
    print(wide.to_string())
    print(f"\nWrote {len(tables) + 2} files to {out_dir}")


if __name__ == "__main__":
    main()
