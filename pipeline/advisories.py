"""Look up GitHub-reviewed advisories that affect one package version, via the REST API.

The security step now uses advisory_db.py (a local snapshot, no API calls). This module
is kept for `normalise` and to check the local matching against GitHub's own answers:
on 2026-12-12 the two agreed on 43,405 of 43,430 cached lookups (99.94%); the rest were
non-release versions (`21.0.0-next`), names GitHub's spelling search missed
(`jupyter_server`) and advisories edited after GitHub answered.

Uses GET /advisories?type=reviewed&ecosystem=<eco>&affects=<package>@<version>,
so GitHub's own range logic decides whether a version is affected. That avoids
re-implementing version comparison for every ecosystem.

Package spellings: with a version, `affects` matches the package name exactly as
the advisory spells it (checked 2026-12-11: pip `jinja2@3.1.5` finds nothing,
`Jinja2@3.1.5` finds GHSA-cpwx-vrp4-4pq7), and one package's advisories can use
several spellings (flask-cors 4.0.0: four under `flask-cors`, one under
`Flask-Cors`). Without a version, `affects` ignores case but not `-` vs `_`. So for
ecosystems whose names ignore case (pip, nuget), the spellings in use are looked up
once per package (by name only, with the name as given and normalised) and every
spelling is queried with the version.

Answers are cached in state.db (table advisories) with the time they were fetched:
`<eco>|<spelling>|<version>` per exact query, `spellings|<eco>|<package>` per package.

Limitation: this is the advisory database as it is *today*. Advisories edited or
withdrawn since a PR was opened are seen in their current form. Rebuilding the
database as it was at each PR's creation (from the github/advisory-database Git
history) is a later step in the research plan.
"""

from __future__ import annotations

import json
import re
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


def normalise(ecosystem: str, package: str) -> str:
    """The registry's own notion of "same name": PEP 503 for pip, case for nuget."""
    if ecosystem == "pip":
        return re.sub(r"[-_.]+", "-", package).lower()
    if ecosystem == "nuget":
        return package.lower()
    return package


class AdvisoryLookup:
    def __init__(self, gh, db):
        self.gh = gh            # pipeline.github.GitHub, or None to use the cache only
        self.db = db
        self.api_calls = 0
        self.cache_hits = 0

    def affecting(self, ecosystem: str, package: str, version: str) -> list[dict[str, Any]]:
        merged: dict[str, dict[str, Any]] = {}
        for name in self.spellings(ecosystem, package):
            for adv in self._exact(ecosystem, name, version):
                if adv["ghsa_id"] not in merged:
                    merged[adv["ghsa_id"]] = {**adv, "ranges": list(adv["ranges"])}
                else:
                    ranges = merged[adv["ghsa_id"]]["ranges"]
                    ranges.extend(r for r in adv["ranges"] if r not in ranges)
        return list(merged.values())

    def spellings(self, ecosystem: str, package: str) -> list[str]:
        """Every spelling of `package` that advisories use, `package` itself first."""
        if ecosystem not in ("pip", "nuget"):
            return [package]
        key = f"spellings|{ecosystem}|{package}"
        found = self._cached(key)
        if found is None:
            target = normalise(ecosystem, package)
            names = set()
            for query in dict.fromkeys([package, target]):
                for adv in self._fetch(ecosystem, query):
                    for v in adv.get("vulnerabilities") or []:
                        name = (v.get("package") or {}).get("name") or ""
                        if normalise(ecosystem, name) == target:
                            names.add(name)
            found = sorted(names - {package})
            self._store(key, found)
        return [package] + found

    def _exact(self, ecosystem: str, package: str, version: str) -> list[dict[str, Any]]:
        key = f"{ecosystem}|{package}|{version}"
        slim = self._cached(key)
        if slim is not None:
            return slim
        slim = []
        for adv in self._fetch(ecosystem, f"{package}@{version}"):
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
        self._store(key, slim)
        return slim

    def _fetch(self, ecosystem: str, affects: str):
        if self.gh is None:
            raise RuntimeError("Advisory not cached and no GitHub client available")
        self.api_calls += 1
        return list(self.gh.rest_all("/advisories", type="reviewed", ecosystem=ecosystem,
                                     affects=affects, per_page=100))

    def _cached(self, key: str):
        row = self.db.execute("SELECT value FROM advisories WHERE key=?", (key,)).fetchone()
        if row is None:
            return None
        self.cache_hits += 1
        return json.loads(row[0])

    def _store(self, key: str, value) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO advisories VALUES(?,?,?)",
                            (key, json.dumps(value), now()))
