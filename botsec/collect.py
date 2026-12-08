"""Find repositories, list their bot PRs, and count CVE-fixing PRs."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterator

from .advisories import AdvisoryLookup
from .cache import Cache
from .github import GitHubClient
from .matching import MatchOptions, match_update
from .parsing import parse_pr

log = logging.getLogger(__name__)

# GitHub search author qualifiers for the hosted bots.
# Self-hosted Renovate runs under other account names and is not covered here.
BOT_AUTHORS = {"dependabot": "app/dependabot", "renovate": "app/renovate"}

DISCOVERY_QUERY = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 100, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { repository { nameWithOwner stargazerCount isFork isArchived } } }
  }
}
"""

COUNT_QUERY = """
query($q: String!) { search(query: $q, type: ISSUE, first: 1) { issueCount } }
"""

PR_QUERY = """
query($q: String!, $after: String) {
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        number url title body state createdAt mergedAt closedAt
        headRefName baseRefName
        author { login }
        labels(first: 20) { nodes { name } }
        files(first: 100) { totalCount nodes { path } }
      }
    }
  }
}
"""

CONFIG_PATHS = {
    "dependabot": [".github/dependabot.yml", ".github/dependabot.yaml"],
    "renovate": [
        "renovate.json",
        "renovate.json5",
        ".github/renovate.json",
        ".github/renovate.json5",
        ".gitlab/renovate.json",
        ".gitlab/renovate.json5",
        ".renovaterc",
        ".renovaterc.json",
        ".renovaterc.json5",
    ],
}


def _repo_meta_query() -> str:
    aliases = []
    for bot, paths in CONFIG_PATHS.items():
        for i, path in enumerate(paths):
            aliases.append(f'{bot}{i}: object(expression: "HEAD:{path}") {{ ... on Blob {{ byteSize }} }}')
    return (
        "query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) {"
        " nameWithOwner url stargazerCount isFork isArchived createdAt pushedAt"
        " primaryLanguage { name } defaultBranchRef { name } "
        + " ".join(aliases)
        + " } }"
    )


REPO_META_QUERY = _repo_meta_query()


@dataclass
class Settings:
    mode: str  # dependabot | renovate | either
    since: date
    until: date
    min_security: int
    min_stars: int = 10
    include_forks: bool = False
    include_archived: bool = False
    exclusive: bool = False
    max_prs_per_bot: int = 3000
    match: MatchOptions = field(default_factory=MatchOptions)

    @property
    def bots(self) -> list[str]:
        return ["dependabot", "renovate"] if self.mode == "either" else [self.mode]


# ------------------------------------------------------------------------- discovery
def discover_repos(
    client: GitHubClient, settings: Settings, discover_from: date, discover_to: date
) -> Iterator[dict[str, Any]]:
    """Yield candidate repositories that had bot PRs opened in the discovery window.

    Walks backwards one day at a time. Each daily search returns at most 1,000 PRs
    (a GitHub search limit), so this is a convenience sample of active repositories,
    not a random sample of all of GitHub.
    """
    seen: set[str] = set()
    day = discover_to
    while day >= discover_from:
        for bot in settings.bots:
            query = f"is:pr author:{BOT_AUTHORS[bot]} created:{day.isoformat()}"
            after = None
            while True:
                data = client.graphql(DISCOVERY_QUERY, {"q": query, "after": after})["search"]
                for node in data["nodes"]:
                    repo = (node or {}).get("repository")
                    if not repo or repo["nameWithOwner"] in seen:
                        continue
                    seen.add(repo["nameWithOwner"])
                    if repo["stargazerCount"] < settings.min_stars:
                        continue
                    if repo["isFork"] and not settings.include_forks:
                        continue
                    if repo["isArchived"] and not settings.include_archived:
                        continue
                    yield {"repo": repo["nameWithOwner"], "found_via": bot, "found_on": day.isoformat()}
                if not data["pageInfo"]["hasNextPage"]:
                    break
                after = data["pageInfo"]["endCursor"]
        day -= timedelta(days=1)


# ------------------------------------------------------------------------- per repo
def repo_metadata(client: GitHubClient, cache: Cache, repo: str) -> dict[str, Any] | None:
    hit = cache.get("repo_meta", repo)
    if hit is not None:
        return hit["value"]
    owner, name = repo.split("/", 1)
    data = client.graphql(REPO_META_QUERY, {"owner": owner, "name": name}).get("repository")
    if data is None:
        return None
    meta = {
        "repo": data["nameWithOwner"],
        "url": data["url"],
        "stars": data["stargazerCount"],
        "is_fork": data["isFork"],
        "is_archived": data["isArchived"],
        "created_at": data["createdAt"],
        "pushed_at": data["pushedAt"],
        "primary_language": (data.get("primaryLanguage") or {}).get("name"),
        "default_branch": (data.get("defaultBranchRef") or {}).get("name"),
    }
    for bot, paths in CONFIG_PATHS.items():
        found = [p for i, p in enumerate(paths) if data.get(f"{bot}{i}")]
        meta[f"{bot}_config"] = ";".join(found)
    cache.put("repo_meta", repo, meta)
    return meta


def count_bot_prs(client: GitHubClient, cache: Cache, repo: str, bot: str, since: date, until: date) -> int:
    key = f"{repo}|{bot}|{since}|{until}"
    hit = cache.get("pr_count", key)
    if hit is not None:
        return hit["value"]
    q = f"repo:{repo} is:pr author:{BOT_AUTHORS[bot]} created:{since}..{until}"
    count = client.graphql(COUNT_QUERY, {"q": q})["search"]["issueCount"]
    cache.put("pr_count", key, count)
    return count


def list_bot_prs(
    client: GitHubClient, cache: Cache, repo: str, bot: str, since: date, until: date, limit: int
) -> tuple[list[dict[str, Any]], str]:
    """All PRs by the bot in the repo created in [since, until]. Returns (prs, fetched_at)."""
    key = f"{repo}|{bot}|{since}|{until}"
    hit = cache.get("prs", key)
    if hit is not None:
        return hit["value"], hit["fetched_at"]

    prs: dict[int, dict[str, Any]] = {}
    ranges = [(since, until)]
    while ranges and len(prs) < limit:
        start, end = ranges.pop(0)
        q = f"repo:{repo} is:pr author:{BOT_AUTHORS[bot]} created:{start}..{end}"
        after = None
        first_page = True
        while True:
            data = client.graphql(PR_QUERY, {"q": q, "after": after})["search"]
            if first_page and data["issueCount"] > 1000 and start < end:
                mid = start + (end - start) // 2
                ranges[:0] = [(start, mid), (mid + timedelta(days=1), end)]
                break
            if first_page and data["issueCount"] > 1000:
                log.warning("%s: more than 1000 %s PRs on %s; only 1000 can be listed", repo, bot, start)
            first_page = False
            for node in data["nodes"]:
                if node and "number" in node:
                    prs[node["number"]] = node
            if not data["pageInfo"]["hasNextPage"] or len(prs) >= limit:
                break
            after = data["pageInfo"]["endCursor"]

    result = sorted(prs.values(), key=lambda p: p["createdAt"])[:limit]
    fetched_at = cache.put("prs", key, result)
    return result, fetched_at


def analyse_repo(
    client: GitHubClient,
    cache: Cache,
    lookup: AdvisoryLookup,
    repo: str,
    settings: Settings,
) -> dict[str, Any]:
    """Collect and match one repository. Returns summary, PR rows, pair rows and raw PRs."""
    meta = repo_metadata(client, cache, repo)
    if meta is None:
        return {"summary": None, "prs": [], "pairs": [], "raw": []}

    summary: dict[str, Any] = dict(meta)
    pr_rows: list[dict[str, Any]] = []
    pair_rows: list[dict[str, Any]] = []
    raw: list[dict[str, Any]] = []

    bots_with_prs = []
    for bot in ("dependabot", "renovate"):
        if bot in settings.bots:
            prs, fetched_at = list_bot_prs(client, cache, repo, bot, settings.since, settings.until, settings.max_prs_per_bot)
            n_prs = len(prs)
        else:
            # Only a count, to know whether the repo also uses the other bot.
            prs, fetched_at = [], None
            n_prs = count_bot_prs(client, cache, repo, bot, settings.since, settings.until)
        summary[f"{bot}_prs"] = n_prs
        if n_prs:
            bots_with_prs.append(bot)

        security_prs = 0
        parsed_prs = 0
        unmapped = 0
        for pr in prs:
            files = [f["path"] for f in ((pr.get("files") or {}).get("nodes") or [])]
            parsed = parse_pr(bot, pr["title"], pr.get("body"), pr.get("headRefName") or "", files)
            if parsed.updates:
                parsed_prs += 1
            if parsed.unmapped_ecosystem:
                unmapped += 1
            pr_pairs = []
            for update in parsed.updates:
                for pair in match_update(update, pr["createdAt"], lookup, settings.match):
                    pr_pairs.append(pair)
            n_counted = sum(1 for p in pr_pairs if p["counted"])
            if n_counted:
                security_prs += 1
            base = {
                "repo": repo,
                "bot": bot,
                "pr_number": pr["number"],
                "pr_url": pr["url"],
                "pr_title": pr["title"],
                "pr_state": pr["state"],
                "pr_created_at": pr["createdAt"],
                "pr_merged_at": pr.get("mergedAt"),
                "pr_closed_at": pr.get("closedAt"),
                "head_ref": pr.get("headRefName"),
                "base_ref": pr.get("baseRefName"),
                "bot_security_marker": parsed.bot_security_marker,
            }
            pr_rows.append(
                {
                    **base,
                    "labels": ";".join(l["name"] for l in ((pr.get("labels") or {}).get("nodes") or [])),
                    "n_updates": len(parsed.updates),
                    "ecosystems": ";".join(sorted({e for u in parsed.updates for e in u.ecosystems})),
                    "unmapped_ecosystem": parsed.unmapped_ecosystem or "",
                    "cve_ids_in_body": ";".join(parsed.cve_ids_in_body),
                    "ghsa_ids_in_body": ";".join(parsed.ghsa_ids_in_body),
                    "body_truncated": parsed.body_truncated,
                    "n_pairs": len(pr_pairs),
                    "n_counted_pairs": n_counted,
                    "is_security_pr": n_counted > 0,
                    "prs_fetched_at": fetched_at,
                }
            )
            for pair in pr_pairs:
                pair_rows.append(
                    {
                        **base,
                        **pair,
                        "advisory_id_in_body": pair["ghsa_id"] in parsed.ghsa_ids_in_body
                        or (pair["cve_id"] or "") in parsed.cve_ids_in_body,
                    }
                )
            raw.append({"repo": repo, "bot": bot, "fetched_at": fetched_at, "pr": pr})

        summary[f"{bot}_prs_with_parsed_updates"] = parsed_prs if bot in settings.bots else ""
        summary[f"{bot}_prs_unmapped_ecosystem"] = unmapped if bot in settings.bots else ""
        summary[f"{bot}_security_prs"] = security_prs if bot in settings.bots else ""

    summary["bots_used"] = "+".join(bots_with_prs) or "none"
    summary["security_prs"] = sum(summary[f"{b}_security_prs"] or 0 for b in settings.bots)
    summary["security_pairs"] = sum(1 for p in pair_rows if p["counted"])

    reason = ""
    if not any(summary[f"{b}_prs"] for b in settings.bots):
        reason = "no bot PRs in date range"
    elif settings.exclusive and settings.mode != "either" and len(bots_with_prs) > 1:
        reason = "also uses the other bot (--exclusive)"
    elif summary["security_prs"] < settings.min_security:
        reason = f"fewer than {settings.min_security} security PRs"
    summary["accepted"] = reason == ""
    summary["rejected_reason"] = reason
    return {"summary": summary, "prs": pr_rows, "pairs": pair_rows, "raw": raw}
