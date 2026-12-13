"""Local advisory matching (advisory_db.py, versions.py) on hand-made OSV advisories.

The cases are the ones that differed from GitHub's REST answers until handled: ranges
with a lower bound the displayed range leaves out, open-ended ranges bounded only by the
displayed range, name spellings, requirement strings with a comma, and `14.x`."""
import pytest

from pipeline.advisory_db import LocalAdvisories, index_of, range_string
from pipeline.versions import affected, key


def osv(ghsa, eco, name, events=None, versions=None, known=None, withdrawn=None, severity="HIGH"):
    entry = {"package": {"ecosystem": eco, "name": name}}
    if events:
        entry["ranges"] = [{"type": "ECOSYSTEM", "events": events}]
    if versions:
        entry["versions"] = versions
    if known:
        entry["database_specific"] = {"last_known_affected_version_range": known}
    adv = {"id": ghsa, "aliases": ["CVE-2026-1"], "summary": "s", "published": "2026-01-01T00:00:00Z",
           "modified": "2026-02-01T00:00:00Z", "affected": [entry],
           "database_specific": {"severity": severity, "github_reviewed_at": "2026-01-02T00:00:00Z"}}
    if withdrawn:
        adv["withdrawn"] = withdrawn
    return adv


def ids(lookup, eco, pkg, ver):
    return sorted(a["ghsa_id"] for a in lookup.affecting(eco, pkg, ver))


@pytest.mark.parametrize("eco,lo,hi", [
    ("pip", "1.0rc1", "1.0"), ("pip", "1.0", "1.0.post1"), ("pip", "1.0.dev1", "1.0a1"),
    ("pip", "2.9", "2.10"), ("npm", "1.0.0-beta.2", "1.0.0-beta.11"), ("npm", "1.0.0-rc.1", "1.0.0"),
    ("npm", "1.9.9", "1.10.0"), ("npm", "14.x", "14.0.1"), ("rubygems", "1.0.0.pre", "1.0.0"),
    ("rubygems", "2.9.2", "2.10.0"), ("maven", "1.0-alpha1", "1.0"), ("maven", "1.0", "1.0-sp1"),
    ("maven", "1.0-sp1", "1.0.1"), ("rust", "0.9.0", "0.10.0")])
def test_version_order(eco, lo, hi):
    assert key(eco, lo) < key(eco, hi)


def test_equal_versions():
    assert key("pip", "1.0") == key("pip", "1.0.0")
    assert key("rubygems", "1.0") == key("rubygems", "1.0.0")
    assert key("maven", "1.0") == key("maven", "1.0.0-ga")
    assert key("npm", "v1.2.3") == key("npm", "1.2.3+build5")


def test_intervals():
    assert affected("npm", "1.5.0", [["1.0.0", "2.0.0", None]])
    assert not affected("npm", "2.0.0", [["1.0.0", "2.0.0", None]])
    assert affected("npm", "2.0.0", [["0", None, "2.0.0"]])
    assert not affected("npm", "0.9.0", [["1.0.0", "2.0.0", None]])
    assert affected("npm", "9.9.9", [["1.0.0", None, None]])                  # no end
    assert affected("pip", "0.7.246", [], ["0.7.246"])
    assert affected("npm", "not-a-version", [["0", "1.0.0", None]]) is None


def test_fields_match_the_rest_api():
    lookup = LocalAdvisories(index_of([osv("GHSA-a", "PyPI", "Jinja2", [{"introduced": "0"}, {"fixed": "3.1.6"}],
                                           known="<= 3.1.5", severity="MODERATE")]))
    [a] = lookup.affecting("pip", "jinja2", "3.1.5")
    assert a["severity"] == "medium" and a["cve_id"] == "CVE-2026-1"
    assert a["published_at"] == "2026-01-01T00:00:00Z" and a["withdrawn_at"] is None
    assert a["ranges"] == [{"package": "Jinja2", "vulnerable_version_range": "<= 3.1.5",
                            "first_patched_version": "3.1.6"}]
    assert range_string({"ranges": [{"events": [{"introduced": "2.0"}, {"fixed": "2.5"}]}]}) == ">= 2.0, < 2.5"


def test_lower_bound_comes_from_events():
    # GitHub displays "<= 20.3.16" but the range starts at 20.0.0-next.0: 19.x is not affected.
    lookup = LocalAdvisories(index_of([osv("GHSA-a", "npm", "@angular/core",
                                           [{"introduced": "20.0.0-next.0"}, {"fixed": "20.3.17"}],
                                           known="<= 20.3.16")]))
    assert ids(lookup, "npm", "@angular/core", "19.2.19") == []
    assert ids(lookup, "npm", "@angular/core", "20.3.16") == ["GHSA-a"]


def test_open_range_bounded_by_displayed_range():
    # Events say "from 3.21.6" with no end; GitHub bounds it with "< 4.0.0".
    lookup = LocalAdvisories(index_of([osv("GHSA-a", "npm", "nuxt", [{"introduced": "3.21.6"}], known="< 4.0.0")]))
    assert ids(lookup, "npm", "nuxt", "3.21.7") == ["GHSA-a"]
    assert ids(lookup, "npm", "nuxt", "4.3.0") == []


def test_pip_names_compare_by_pep503():
    lookup = LocalAdvisories(index_of([
        osv("GHSA-a", "PyPI", "jupyter_server", [{"introduced": "0"}, {"fixed": "2.21.0"}]),
        osv("GHSA-b", "PyPI", "Flask-Cors", [{"introduced": "0"}, {"fixed": "5.0.0"}]),
        osv("GHSA-c", "PyPI", "flask-cors", [{"introduced": "0"}, {"fixed": "6.0.0"}])]))
    assert ids(lookup, "pip", "jupyter-server", "2.17.0") == ["GHSA-a"]
    assert ids(lookup, "pip", "flask_cors", "4.0.0") == ["GHSA-b", "GHSA-c"]
    assert ids(lookup, "pip", "flask-cors", "5.5.0") == ["GHSA-c"]


def test_npm_names_are_exact_and_ecosystems_separate():
    lookup = LocalAdvisories(index_of([osv("GHSA-a", "npm", "Foo", [{"introduced": "0"}, {"fixed": "2.0.0"}]),
                                       osv("GHSA-b", "PyPI", "foo", [{"introduced": "0"}, {"fixed": "2.0.0"}])]))
    assert ids(lookup, "npm", "foo", "1.0.0") == []
    assert ids(lookup, "npm", "Foo", "1.0.0") == ["GHSA-a"]
    assert ids(lookup, "pip", "foo", "1.0.0") == ["GHSA-b"]


def test_requirement_with_comma_reads_up_to_the_comma():
    lookup = LocalAdvisories(index_of([osv("GHSA-a", "PyPI", "Pygments", [{"introduced": "0"}, {"fixed": "2.20.0"}])]))
    assert ids(lookup, "pip", "Pygments", "2.15,<2.16") == ["GHSA-a"]


def test_withdrawn_advisories_are_returned_marked():
    lookup = LocalAdvisories(index_of([osv("GHSA-a", "npm", "x", [{"introduced": "0"}, {"fixed": "2.0.0"}],
                                           withdrawn="2026-03-01T00:00:00Z")]))
    [a] = lookup.affecting("npm", "x", "1.0.0")
    assert a["withdrawn_at"] == "2026-03-01T00:00:00Z"


def test_several_ranges_of_one_advisory_merge():
    adv = osv("GHSA-a", "npm", "x", [{"introduced": "0"}, {"fixed": "1.2.0"}])
    adv["affected"].append({"package": {"ecosystem": "npm", "name": "x"},
                            "ranges": [{"type": "ECOSYSTEM", "events": [{"introduced": "2.0.0"}, {"fixed": "2.1.0"}]}]})
    lookup = LocalAdvisories(index_of([adv]))
    assert ids(lookup, "npm", "x", "2.0.5") == ["GHSA-a"]
    assert ids(lookup, "npm", "x", "1.5.0") == []
    [a] = lookup.affecting("npm", "x", "1.0.0")
    assert [r["first_patched_version"] for r in a["ranges"]] == ["1.2.0"]
