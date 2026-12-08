"""Advisory matching: decide which (PR, advisory) pairs are CVE fixes.

A pair counts when all three hold (the rule from He et al. 2023, used for both bots):
  1. the PR's old version is affected by the advisory,
  2. the new version is no longer affected (at or beyond the fixed version),
  3. the advisory was already published when the PR was opened.

Withdrawn advisories are recorded but never counted. Pairs that fail rule 3 are
recorded with counted=False, because "the PR fixed it before the advisory was
public" can be interesting later.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from .parsing import Update


class Lookup(Protocol):
    def affecting(self, ecosystem: str, package: str, version: str) -> list[dict[str, Any]]: ...


@dataclass
class MatchOptions:
    include_actions: bool = False  # GitHub Actions are CI dependencies, not code dependencies
    require_cve: bool = False  # only count advisories that have a CVE ID


def parse_ts(value: str | None) -> datetime | None:
    if not value:
        return None
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def match_update(update: Update, pr_created_at: str, lookup: Lookup, options: MatchOptions) -> list[dict[str, Any]]:
    created = parse_ts(pr_created_at)
    pairs: list[dict[str, Any]] = []
    for eco in update.ecosystems:
        if eco == "actions" and not options.include_actions:
            continue
        before = lookup.affecting(eco, update.package, update.old_version)
        if not before:
            continue
        still_affected = {a["ghsa_id"] for a in lookup.affecting(eco, update.package, update.new_version)}
        for adv in before:
            if adv["ghsa_id"] in still_affected:
                continue
            published = parse_ts(adv.get("published_at"))
            published_before_pr = bool(published and created and published <= created)
            withdrawn = bool(adv.get("withdrawn_at"))
            counted = published_before_pr and not withdrawn and (bool(adv.get("cve_id")) or not options.require_cve)
            pairs.append(
                {
                    "ecosystem": eco,
                    "package": update.package,
                    "old_version": update.old_version,
                    "new_version": update.new_version,
                    "ecosystem_source": update.ecosystem_source,
                    "ghsa_id": adv["ghsa_id"],
                    "cve_id": adv.get("cve_id"),
                    "severity": adv.get("severity"),
                    "advisory_summary": adv.get("summary"),
                    "advisory_published_at": adv.get("published_at"),
                    "advisory_github_reviewed_at": adv.get("github_reviewed_at"),
                    "advisory_nvd_published_at": adv.get("nvd_published_at"),
                    "advisory_withdrawn_at": adv.get("withdrawn_at"),
                    "first_patched_versions": ";".join(
                        r["first_patched_version"] for r in adv.get("ranges", []) if r.get("first_patched_version")
                    ),
                    "published_before_pr": published_before_pr,
                    "counted": counted,
                }
            )
    return pairs
