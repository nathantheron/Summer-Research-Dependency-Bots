"""GitHub-reviewed advisories from a local copy of github/advisory-database.

The GitHub Advisory Database is kept as the public Git repository
github/advisory-database: one OSV JSON file per advisory. A pinned snapshot of its
advisories/github-reviewed folder replaces the REST queries in advisories.py, so the
security step makes no API calls and every PR is matched against the same snapshot.
The snapshot's commit is recorded with each security run.

Matching follows what the REST API returns for `affects=<package>@<version>`:
- the package name is compared the way the registry compares names (PEP 503 for pip,
  case for nuget and composer, exact otherwise: see advisories.normalise);
- a version is affected when it lies in one of the OSV ranges (from an `introduced`
  event up to a `fixed` or `last_affected` one) or in the advisory's explicit list of
  versions, with versions compared by the ecosystem's own rules (versions.py), and,
  when the advisory gives one, also within database_specific.
  last_known_affected_version_range. That string is what GitHub displays as
  `vulnerable_version_range`; it bounds ranges whose events have no end, but can
  leave out the lower bound (`<= 20.3.16` for a range introduced in 20.0.0), hence
  both;
- withdrawn advisories are returned with withdrawn_at set, as the REST API returns
  them (matching.py records them and never counts them);
- a version written as a requirement with a comma (`2.15,<2.16`) is read up to the
  comma, as the REST API did (`affects` takes a comma-separated list).

Advisory fields are mapped to the names the REST API uses (ghsa_id, cve_id, severity
as low/medium/high/critical, published_at, withdrawn_at, ...), so matching.py and
everything downstream are unchanged.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from .advisories import normalise
from .versions import affected as version_affected, in_range

REPO_URL = "https://github.com/github/advisory-database.git"
REVIEWED = "advisories/github-reviewed"
INDEX_VERSION = 3

# REST API ecosystem names (used throughout the pipeline) -> OSV ecosystem names.
OSV_ECOSYSTEM = {
    "npm": "npm",
    "pip": "PyPI",
    "rust": "crates.io",
    "maven": "Maven",
    "rubygems": "RubyGems",
    "nuget": "NuGet",
    "composer": "Packagist",
    "go": "Go",
    "actions": "GitHub Actions",
    "pub": "Pub",
    "erlang": "Hex",
    "swift": "SwiftURL",
}
API_ECOSYSTEM = {v: k for k, v in OSV_ECOSYSTEM.items()}
_SEVERITY = {"LOW": "low", "MODERATE": "medium", "HIGH": "high", "CRITICAL": "critical"}


def clone(path: Path) -> None:
    """Shallow, sparse clone of the reviewed advisories (about 40k files)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    print("Downloading the GitHub Advisory Database to %s ..." % path, flush=True)
    subprocess.run(["git", "clone", "--depth", "1", "--filter=blob:none", "--sparse",
                    REPO_URL, str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "sparse-checkout", "set", REVIEWED], check=True)


def head_commit(path: Path) -> tuple[str, str]:
    """(commit hash, commit time) of the snapshot."""
    out = subprocess.run(["git", "-C", str(path), "log", "-1", "--format=%H %cI"],
                         check=True, capture_output=True, text=True).stdout.split()
    return out[0], out[1]


def range_string(affected: dict[str, Any]) -> str:
    """GitHub's vulnerable_version_range for one OSV `affected` entry."""
    known = (affected.get("database_specific") or {}).get("last_known_affected_version_range")
    if known:
        return known
    parts = []
    for r in affected.get("ranges") or []:
        bound = []
        for e in r.get("events") or []:
            if "introduced" in e and e["introduced"] != "0":
                bound.append(">= " + e["introduced"])
            elif "fixed" in e:
                bound.append("< " + e["fixed"])
            elif "last_affected" in e:
                bound.append("<= " + e["last_affected"])
        parts.append(", ".join(bound) if bound else ">= 0")
    if not parts and affected.get("versions"):
        return " || ".join("= " + v for v in affected["versions"])
    return " || ".join(parts)


def intervals(affected: dict[str, Any]) -> list[list]:
    """[[introduced, fixed, last_affected], ...] from the OSV events (None = open)."""
    out = []
    for r in affected.get("ranges") or []:
        cur = None
        for e in r.get("events") or []:
            if "introduced" in e:
                if cur:
                    out.append(cur)
                cur = [e["introduced"], None, None]
            elif cur and "fixed" in e:
                cur[1] = e["fixed"]
                out.append(cur)
                cur = None
            elif cur and "last_affected" in e:
                cur[2] = e["last_affected"]
                out.append(cur)
                cur = None
        if cur:
            out.append(cur)
    return out


def first_patched(affected: dict[str, Any]) -> str | None:
    for r in affected.get("ranges") or []:
        for e in r.get("events") or []:
            if "fixed" in e:
                return e["fixed"]
    return None


def slim(adv: dict[str, Any]) -> dict[str, Any]:
    """An OSV advisory in the REST API's field names, minus its affected list."""
    spec = adv.get("database_specific") or {}
    cves = [a for a in adv.get("aliases") or [] if a.startswith("CVE-")]
    return {
        "ghsa_id": adv["id"],
        "cve_id": cves[0] if cves else None,
        "summary": adv.get("summary"),
        "severity": _SEVERITY.get(spec.get("severity") or "", (spec.get("severity") or "").lower() or None),
        "published_at": adv.get("published"),
        "github_reviewed_at": spec.get("github_reviewed_at"),
        "nvd_published_at": spec.get("nvd_published_at"),
        "withdrawn_at": adv.get("withdrawn"),
        "updated_at": adv.get("modified"),
        "html_url": "https://github.com/advisories/" + adv["id"],
    }


def build_index(path: Path) -> dict[str, Any]:
    files = sorted((path / REVIEWED).rglob("*.json"))
    return index_of(json.loads(f.read_text(encoding="utf-8")) for f in files)


def index_of(osv_advisories) -> dict[str, Any]:
    """{"advisories": {ghsa: slim}, "packages": {"<eco>|<normalised name>": [entry]}}."""
    advisories: dict[str, Any] = {}
    packages: dict[str, list] = {}
    for adv in osv_advisories:
        advisories[adv["id"]] = slim(adv)
        for affected in adv.get("affected") or []:
            pkg = affected.get("package") or {}
            eco = API_ECOSYSTEM.get(pkg.get("ecosystem"))
            if eco is None or not pkg.get("name"):
                continue
            packages.setdefault("%s|%s" % (eco, normalise(eco, pkg["name"])), []).append({
                "ghsa_id": adv["id"],
                "package": pkg["name"],
                "vulnerable_version_range": range_string(affected),
                "intervals": intervals(affected),
                "versions": affected.get("versions") or [],
                "known": (affected.get("database_specific") or {}).get("last_known_affected_version_range"),
                "first_patched_version": first_patched(affected),
            })
    return {"advisories": advisories, "packages": packages}


class LocalAdvisories:
    """Drop-in for advisories.AdvisoryLookup.affecting, from a local snapshot.

    The snapshot is never updated here: every repo is matched against the same commit.
    To move to a newer one, `git -C data/advisory-database pull` (or delete the folder)
    and rerun the security step, which recomputes every repo."""

    def __init__(self, index: dict[str, Any], commit: str = "", commit_time: str = ""):
        self.commit, self.commit_time = commit, commit_time
        self.advisories = index["advisories"]
        self.packages = index["packages"]
        self.cache_hits = 0
        self.unparsed: dict[tuple[str, str], int] = {}   # (eco, version) not comparable

    @classmethod
    def open(cls, path: Path, download: bool = True) -> "LocalAdvisories":
        """The snapshot at `path`, cloned first if missing; its index is built once."""
        path = Path(path)
        if not (path / REVIEWED).is_dir():
            if not download:
                raise SystemExit("No advisory database at %s" % path)
            clone(path)
        commit, commit_time = head_commit(path)
        index_file = path / (".index-v%d-%s.json" % (INDEX_VERSION, commit))
        if index_file.exists():
            index = json.loads(index_file.read_text(encoding="utf-8"))
        else:
            print("Indexing the advisory database (once per snapshot, about a minute) ...",
                  flush=True)
            index = build_index(path)
            for old in path.glob(".index-*.json"):
                old.unlink()
            index_file.write_text(json.dumps(index), encoding="utf-8")
        return cls(index, commit, commit_time)

    def source(self) -> str:
        return "github/advisory-database @ %s (%s), advisories/github-reviewed" % (
            self.commit, self.commit_time)

    def affecting(self, ecosystem: str, package: str, version: str) -> list[dict[str, Any]]:
        self.cache_hits += 1
        merged: dict[str, dict[str, Any]] = {}
        version = version.split(",", 1)[0]
        for entry in self.packages.get("%s|%s" % (ecosystem, normalise(ecosystem, package)), ()):
            hit = version_affected(ecosystem, version, entry["intervals"], entry["versions"])
            if hit and entry["known"]:
                hit = in_range(ecosystem, version, entry["known"])
            if hit is None:
                self.unparsed[(ecosystem, version)] = self.unparsed.get((ecosystem, version), 0) + 1
                continue
            if not hit:
                continue
            rng = {k: entry[k] for k in ("package", "vulnerable_version_range", "first_patched_version")}
            if entry["ghsa_id"] in merged:
                if rng not in merged[entry["ghsa_id"]]["ranges"]:
                    merged[entry["ghsa_id"]]["ranges"].append(rng)
            else:
                merged[entry["ghsa_id"]] = {**self.advisories[entry["ghsa_id"]], "ranges": [rng]}
        return list(merged.values())
