"""AdvisoryLookup against a fake GitHub that behaves like GET /advisories did on 2026-12-11:
with a version, `affects` matches the package name exactly; without one, it ignores case
but not `-` vs `_`.
"""
import sqlite3

from pipeline.advisories import AdvisoryLookup


def adv(ghsa, name, affected, fixed):
    return {"ghsa_id": ghsa, "cve_id": None, "severity": "high", "summary": ghsa,
            "published_at": "2025-01-01T00:00:00Z", "affected": affected,
            "vulnerabilities": [{"package": {"name": name}, "vulnerable_version_range": "x",
                                 "first_patched_version": fixed}]}


ADVISORIES = [
    adv("GHSA-old", "jinja2", {"3.1.3", "3.1.4"}, "3.1.5"),
    adv("GHSA-new", "Jinja2", {"3.1.3", "3.1.4", "3.1.5"}, "3.1.6"),
    adv("GHSA-cors", "Flask-Cors", {"4.0.0"}, "4.0.1"),
    adv("GHSA-npm", "minimatch", {"11.0.8"}, "11.0.10"),
]


class FakeGH:
    def __init__(self):
        self.calls = []

    def rest_all(self, path, ecosystem, affects, **params):
        self.calls.append(affects)
        name, _, version = affects.partition("@")
        for a in ADVISORIES:
            pkg = a["vulnerabilities"][0]["package"]["name"]
            if version and pkg == name and version in a["affected"]:
                yield a
            elif not version and pkg.lower() == name.lower():
                yield a


def lookup():
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE advisories(key TEXT PRIMARY KEY, value TEXT, fetched_at TEXT)")
    return AdvisoryLookup(FakeGH(), db)


def ids(advs):
    return sorted(a["ghsa_id"] for a in advs)


def test_pip_finds_advisories_under_other_capitalisation():
    lk = lookup()
    assert ids(lk.affecting("pip", "jinja2", "3.1.5")) == ["GHSA-new"]
    assert ids(lk.affecting("pip", "jinja2", "3.1.4")) == ["GHSA-new", "GHSA-old"]
    assert lk.affecting("pip", "jinja2", "3.1.6") == []


def test_pip_name_with_underscore_finds_dashed_advisory():
    lk = lookup()
    advs = lk.affecting("pip", "flask_cors", "4.0.0")
    assert ids(advs) == ["GHSA-cors"]
    assert advs[0]["ranges"][0]["first_patched_version"] == "4.0.1"


def test_spellings_and_answers_are_cached():
    lk = lookup()
    lk.affecting("pip", "jinja2", "3.1.5")
    lk.gh.calls.clear()
    lk.affecting("pip", "jinja2", "3.1.5")
    assert lk.gh.calls == []
    lk.affecting("pip", "jinja2", "3.1.2")           # spellings known: only exact queries
    assert sorted(lk.gh.calls) == ["Jinja2@3.1.2", "jinja2@3.1.2"]


def test_npm_queries_only_the_name_as_given():
    lk = lookup()
    assert ids(lk.affecting("npm", "minimatch", "11.0.8")) == ["GHSA-npm"]
    assert lk.gh.calls == ["minimatch@11.0.8"]
