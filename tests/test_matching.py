"""Advisory-matching rules, using a fake lookup instead of the GitHub API.

The fake data mirrors a real advisory: GHSA-vj76-c3g6-qr5v / CVE-2025-59343 affects
tar-fs >= 3.0.0, < 3.1.1 and was published 2025-09-24.
"""

import unittest

from pipeline.matching import MatchOptions, match_update
from pipeline.parsing import Update

TAR_FS = {
    "ghsa_id": "GHSA-vj76-c3g6-qr5v",
    "cve_id": "CVE-2025-59343",
    "severity": "high",
    "summary": "tar-fs symlink validation bypass",
    "published_at": "2025-09-24T18:57:04Z",
    "github_reviewed_at": "2025-09-24T18:57:04Z",
    "nvd_published_at": None,
    "withdrawn_at": None,
    "ranges": [{"package": "tar-fs", "vulnerable_version_range": ">= 3.0.0, < 3.1.1", "first_patched_version": "3.1.1"}],
}


class FakeLookup:
    def __init__(self, table):
        self.table = table

    def affecting(self, ecosystem, package, version):
        return self.table.get((ecosystem, package, version), [])


def update(old, new, eco=("npm",)):
    return Update("tar-fs", old, new, eco, "branch")


class MatchingTests(unittest.TestCase):
    def setUp(self):
        self.lookup = FakeLookup({("npm", "tar-fs", "3.1.0"): [TAR_FS], ("npm", "tar-fs", "3.0.5"): [TAR_FS]})
        self.options = MatchOptions()

    def test_fixing_update_after_publication_is_counted(self):
        pairs = match_update(update("3.1.0", "3.1.4"), "2026-11-27T00:33:54Z", self.lookup, self.options)
        self.assertEqual(len(pairs), 1)
        self.assertTrue(pairs[0]["counted"])
        self.assertEqual(pairs[0]["cve_id"], "CVE-2025-59343")
        self.assertEqual(pairs[0]["first_patched_versions"], "3.1.1")

    def test_update_before_publication_is_recorded_not_counted(self):
        pairs = match_update(update("3.1.0", "3.1.4"), "2025-09-01T00:00:00Z", self.lookup, self.options)
        self.assertEqual(len(pairs), 1)
        self.assertFalse(pairs[0]["published_before_pr"])
        self.assertFalse(pairs[0]["counted"])

    def test_update_that_stays_vulnerable_is_not_a_fix(self):
        pairs = match_update(update("3.0.5", "3.1.0"), "2026-11-27T00:00:00Z", self.lookup, self.options)
        self.assertEqual(pairs, [])

    def test_unaffected_old_version_gives_nothing(self):
        self.assertEqual(match_update(update("3.1.1", "3.1.4"), "2026-11-27T00:00:00Z", self.lookup, self.options), [])

    def test_withdrawn_advisory_not_counted(self):
        withdrawn = dict(TAR_FS, withdrawn_at="2026-01-01T00:00:00Z")
        lookup = FakeLookup({("npm", "tar-fs", "3.1.0"): [withdrawn]})
        pairs = match_update(update("3.1.0", "3.1.4"), "2026-11-27T00:00:00Z", lookup, self.options)
        self.assertFalse(pairs[0]["counted"])

    def test_require_cve(self):
        no_cve = dict(TAR_FS, cve_id=None)
        lookup = FakeLookup({("npm", "tar-fs", "3.1.0"): [no_cve]})
        created = "2026-11-27T00:00:00Z"
        self.assertTrue(match_update(update("3.1.0", "3.1.4"), created, lookup, MatchOptions())[0]["counted"])
        self.assertFalse(match_update(update("3.1.0", "3.1.4"), created, lookup, MatchOptions(require_cve=True))[0]["counted"])

    def test_actions_skipped_unless_included(self):
        lookup = FakeLookup({("actions", "tar-fs", "3.1.0"): [TAR_FS]})
        created = "2026-11-27T00:00:00Z"
        self.assertEqual(match_update(update("3.1.0", "3.1.4", ("actions",)), created, lookup, MatchOptions()), [])
        self.assertEqual(
            len(match_update(update("3.1.0", "3.1.4", ("actions",)), created, lookup, MatchOptions(include_actions=True))),
            1,
        )


if __name__ == "__main__":
    unittest.main()
