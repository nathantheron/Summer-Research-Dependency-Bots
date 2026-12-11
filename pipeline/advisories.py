"""Look up GitHub-reviewed advisories that affect one package version.

Uses GET /advisories?type=reviewed&ecosystem=<eco>&affects=<package>@<version>,
so GitHub's own range logic decides whether a version is affected. That avoids
re-implementing version comparison for every ecosystem.

Answers are cached in state.db (table advisories) with the time they were fetched.

Limitation: this is the advisory database as it is *today*. Advisories edited or
withdrawn since a PR was opened are seen in their current form. Rebuilding the
database as it was at each PR's creation (from the github/advisory-database Git
history) is a later step in the research plan.
"""

from __future__ import annotations

import json
from typing import Any

from .db import now

_KEEP = (
    "ghsa_id",
    "cve_id",
    "summary",
    "severity",
    "published_at",
    "github_reviewed_at",
    "nvd_published_at",
    "withdrawn_at",
    "updated_at",
    "html_url",
)


class AdvisoryLookup:
    def __init__(self, gh, db):
        self.gh = gh            # pipeline.github.GitHub, or None to use the cache only
        self.db = db
        self.api_calls = 0
        self.cache_hits = 0

    def affecting(self, ecosystem: str, package: str, version: str) -> list[dict[str, Any]]:
        key = f"{ecosystem}|{package}|{version}"
        row = self.db.execute("SELECT value FROM advisories WHERE key=?", (key,)).fetchone()
        if row is not None:
            self.cache_hits += 1
            return json.loads(row[0])
        if self.gh is None:
            raise RuntimeError("Advisory not cached and no GitHub client available")
        self.api_calls += 1
        slim = []
        for adv in self.gh.rest_all("/advisories", type="reviewed", ecosystem=ecosystem,
                                    affects=f"{package}@{version}", per_page=100):
            item = {k: adv.get(k) for k in _KEEP}
            item["ranges"] = [
                {
                    "package": (v.get("package") or {}).get("name"),
                    "vulnerable_version_range": v.get("vulnerable_version_range"),
                    "first_patched_version": v.get("first_patched_version"),
                }
                for v in adv.get("vulnerabilities") or []
                if ((v.get("package") or {}).get("name") or "").lower() == package.lower()
            ]
            slim.append(item)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO advisories VALUES(?,?,?)",
                            (key, json.dumps(slim), now()))
        return slim
