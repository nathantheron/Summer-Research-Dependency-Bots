"""Command line entry point.

Example:
    python -m botsec collect --bot dependabot --repos 20 --min-security 3
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from . import __version__
from .advisories import AdvisoryLookup
from .cache import Cache, utc_now
from .collect import Settings, analyse_repo, discover_repos
from .github import GitHubClient, GitHubError, load_token
from .matching import MatchOptions

log = logging.getLogger("botsec")

REPO_FIELDS = [
    "repo", "url", "accepted", "rejected_reason", "bots_used", "security_prs", "security_pairs",
    "dependabot_prs", "dependabot_security_prs", "dependabot_prs_with_parsed_updates", "dependabot_prs_unmapped_ecosystem",
    "renovate_prs", "renovate_security_prs", "renovate_prs_with_parsed_updates", "renovate_prs_unmapped_ecosystem",
    "dependabot_config", "renovate_config", "stars", "is_fork", "is_archived", "primary_language",
    "default_branch", "created_at", "pushed_at", "found_via", "found_on",
]
PR_FIELDS = [
    "repo", "bot", "pr_number", "pr_url", "pr_title", "pr_state", "pr_created_at", "pr_merged_at", "pr_closed_at",
    "head_ref", "base_ref", "labels", "bot_security_marker", "n_updates", "ecosystems", "unmapped_ecosystem",
    "cve_ids_in_body", "ghsa_ids_in_body", "body_truncated", "n_pairs", "n_counted_pairs", "is_security_pr",
    "prs_fetched_at",
]
PAIR_FIELDS = [
    "repo", "bot", "pr_number", "pr_url", "pr_title", "pr_state", "pr_created_at", "pr_merged_at", "pr_closed_at",
    "head_ref", "base_ref", "ecosystem", "package", "old_version", "new_version", "ecosystem_source",
    "ghsa_id", "cve_id", "severity", "advisory_summary", "advisory_published_at", "advisory_github_reviewed_at",
    "advisory_nvd_published_at", "advisory_withdrawn_at", "first_patched_versions", "published_before_pr",
    "counted", "bot_security_marker", "advisory_id_in_body",
]


def _date(value: str) -> date:
    return date.fromisoformat(value)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="botsec", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    today = datetime.now(timezone.utc).date()

    c = sub.add_parser("collect", help="find repos and count CVE-fixing bot PRs")
    c.add_argument("--bot", required=True, choices=["dependabot", "renovate", "either"],
                   help="which bot's PRs to look at; 'either' looks at both")
    c.add_argument("--repos", type=int,
                   help="stop after this many repos are accepted (required unless --repo/--repos-file is given)")
    c.add_argument("--min-security", type=int, default=1,
                   help="a repo is accepted if it has at least this many security PRs (default 1)")
    c.add_argument("--since", type=_date, default=date(2024, 1, 1), help="only PRs opened on/after this date (default 2024-01-01)")
    c.add_argument("--until", type=_date, default=today, help="only PRs opened on/before this date (default today, UTC)")
    c.add_argument("--discover-days", type=int, default=30,
                   help="find candidate repos from bot PRs opened in the last N days before --until (default 30)")
    c.add_argument("--repo", action="append", default=[], help="analyse this owner/name instead of discovering (repeatable)")
    c.add_argument("--repos-file", type=Path, help="repos to analyse instead of discovering: a text file with one owner/name per line, "
                        "or a .csv with a 'name' (or 'repo') column, such as final_repos.csv")
    c.add_argument("--min-stars", type=int, default=10, help="skip discovered repos with fewer stars (default 10)")
    c.add_argument("--include-forks", action="store_true", help="keep forked repos (skipped by default)")
    c.add_argument("--include-archived", action="store_true", help="keep archived repos (skipped by default)")
    c.add_argument("--exclusive", action="store_true",
                   help="with --bot dependabot/renovate: reject repos that also have PRs from the other bot")
    c.add_argument("--include-actions", action="store_true",
                   help="also count GitHub Actions (CI) updates; by default only code dependencies count")
    c.add_argument("--require-cve", action="store_true", help="only count advisories that have a CVE ID")
    c.add_argument("--max-candidates", type=int, default=1000, help="give up after checking this many repos (default 1000)")
    c.add_argument("--max-prs-per-bot", type=int, default=3000, help="cap on PRs listed per repo per bot (default 3000)")
    c.add_argument("--out", type=Path, default=Path("data"), help="output folder (default ./data)")
    c.add_argument("--run-name", help="name for this run's output folders (default: UTC timestamp)")
    c.add_argument("-v", "--verbose", action="store_true")
    return parser


class CsvOut:
    """CSV file written row by row, so an interrupted run keeps what it collected."""

    def __init__(self, path: Path, fields: list[str]):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = path.open("w", newline="", encoding="utf-8")
        self.writer = csv.DictWriter(self.handle, fieldnames=fields, extrasaction="ignore")
        self.writer.writeheader()
        self.rows = 0

    def write(self, rows: Iterable[dict[str, Any]]) -> None:
        for row in rows:
            self.writer.writerow(row)
            self.rows += 1
        self.handle.flush()

    def close(self) -> None:
        self.handle.close()


def _repos_from_csv(path: Path) -> list[str]:
    """owner/name values from the `name` (or `repo`) column, e.g. final_repos.csv."""
    with path.open(newline="", encoding="utf-8-sig") as handle:   # -sig: CSVs saved by Excel
        reader = csv.DictReader(handle)
        column = next((c for c in ("name", "repo") if c in (reader.fieldnames or [])), None)
        if column is None:
            raise SystemExit(f"{path}: needs a 'name' or 'repo' column with owner/name values; "
                             f"found columns: {', '.join(reader.fieldnames or []) or 'none'}")
        return [row[column].strip() for row in reader if (row[column] or "").strip()]


def _explicit_repos(args: argparse.Namespace) -> list[str]:
    repos = list(args.repo)
    if args.repos_file:
        if args.repos_file.suffix.lower() == ".csv":
            repos += _repos_from_csv(args.repos_file)
        else:
            for line in args.repos_file.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    repos.append(line)
    return list(dict.fromkeys(repos))   # drop duplicates, keep order


def run_collect(args: argparse.Namespace) -> int:
    explicit = _explicit_repos(args)
    if not explicit and not args.repos:
        print("--repos is required when discovering repositories (or give --repo / --repos-file)", file=sys.stderr)
        return 2
    target = args.repos if not explicit else len(explicit)

    token = load_token()
    try:
        client = GitHubClient(token)
    except GitHubError as exc:
        print(exc, file=sys.stderr)
        return 2

    settings = Settings(
        mode=args.bot,
        since=args.since,
        until=args.until,
        min_security=args.min_security,
        min_stars=args.min_stars,
        include_forks=args.include_forks,
        include_archived=args.include_archived,
        exclusive=args.exclusive,
        max_prs_per_bot=args.max_prs_per_bot,
        match=MatchOptions(include_actions=args.include_actions, require_cve=args.require_cve),
    )
    run_name = args.run_name or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + f"_{args.bot}"
    raw_dir = args.out / "raw" / run_name
    derived_dir = args.out / "derived" / run_name
    raw_dir.mkdir(parents=True, exist_ok=True)
    derived_dir.mkdir(parents=True, exist_ok=True)

    cache = Cache(args.out / "cache.sqlite")
    lookup = AdvisoryLookup(client, cache)

    if explicit:
        candidates: Iterator[dict[str, Any]] = iter({"repo": r, "found_via": "explicit", "found_on": ""} for r in explicit)
    else:
        candidates = discover_repos(client, settings, args.until - timedelta(days=args.discover_days), args.until)

    run_info: dict[str, Any] = {
        "tool": "botsec",
        "version": __version__,
        "started_at": utc_now(),
        "arguments": {k: (str(v) if isinstance(v, (Path, date)) else v) for k, v in vars(args).items()},
        "advisory_source": "GitHub Advisory Database via REST GET /advisories (type=reviewed), state at fetch time; "
                           "see fetched_at in cache.sqlite",
        "notes": [
            "Timestamps are UTC.",
            "Versions are parsed from PR text, not lockfiles; lockfile-only transitive updates are missed.",
            "A PR counts as a security PR when at least one (PR, advisory) pair is counted: old version affected, "
            "new version not affected, advisory published before the PR was opened, advisory not withdrawn.",
        ],
    }

    repos_out = CsvOut(derived_dir / "repos.csv", REPO_FIELDS)
    prs_out = CsvOut(derived_dir / "prs.csv", PR_FIELDS)
    pairs_out = CsvOut(derived_dir / "security_pairs.csv", PAIR_FIELDS)
    raw_handle = (raw_dir / "prs.jsonl").open("w", encoding="utf-8")

    checked = accepted = 0
    status = "completed"
    try:
        for cand in candidates:
            if not explicit and accepted >= args.repos:
                break
            if checked >= args.max_candidates:
                status = "stopped: --max-candidates reached"
                break
            checked += 1
            repo = cand["repo"]
            try:
                result = analyse_repo(client, cache, lookup, repo, settings)
            except GitHubError as exc:
                log.error("%s: skipped after API error: %s", repo, exc)
                continue
            summary = result["summary"]
            if summary is None:
                log.warning("%s: repository not found", repo)
                continue
            summary.update(found_via=cand["found_via"], found_on=cand["found_on"])
            repos_out.write([summary])
            prs_out.write(result["prs"])
            pairs_out.write(result["pairs"])
            for item in result["raw"]:
                raw_handle.write(json.dumps(item) + "\n")
            raw_handle.flush()
            if summary["accepted"]:
                accepted += 1
            bot_info = ", ".join(
                f"{b} {summary[f'{b}_prs']} PRs / {summary[f'{b}_security_prs']} security" for b in settings.bots
            )
            verdict = "ACCEPTED" if summary["accepted"] else f"skip ({summary['rejected_reason']})"
            print(f"[{checked} checked | {accepted}/{target} accepted] {repo}: {bot_info} -> {verdict}", flush=True)
        else:
            if not explicit and accepted < args.repos:
                status = "stopped: ran out of candidate repos (try a larger --discover-days)"
    except KeyboardInterrupt:
        status = "interrupted"
        print("Interrupted; writing what was collected so far.", file=sys.stderr)
    finally:
        for out in (repos_out, prs_out, pairs_out):
            out.close()
        raw_handle.close()
        run_info.update(
            finished_at=utc_now(),
            status=status,
            repos_checked=checked,
            repos_accepted=accepted,
            rows={"repos": repos_out.rows, "prs": prs_out.rows, "security_pairs": pairs_out.rows},
            advisory_api_calls=lookup.api_calls,
            advisory_cache_hits=lookup.cache_hits,
        )
        (derived_dir / "run.json").write_text(json.dumps(run_info, indent=2), encoding="utf-8")
        cache.close()

    print(f"\n{status}: {accepted} accepted out of {checked} checked.")
    print(f"Results: {derived_dir}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if getattr(args, "verbose", False) else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    if args.command == "collect":
        return run_collect(args)
    return 1
