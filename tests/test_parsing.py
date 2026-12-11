"""Parser tests on real Dependabot and Renovate PRs (saved in tests/fixtures, Dec 2026)."""

import json
import unittest
from pathlib import Path

from pipeline.parsing import clean_version, parse_pr, strip_details

FIXTURES = Path(__file__).parent / "fixtures"


def load(name):
    fx = json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))
    bot = "dependabot" if fx["author"].startswith("dependabot") else "renovate"
    return parse_pr(bot, fx["title"], fx["body"], fx["head_ref"], fx["files"])


def as_tuples(parsed):
    return [(u.package, u.old_version, u.new_version, u.ecosystems) for u in parsed.updates]


class CleanVersionTests(unittest.TestCase):
    def test_strips_range_operators_and_prefixes(self):
        self.assertEqual(clean_version("`^7.29.16`"), "7.29.16")
        self.assertEqual(clean_version("==4.2.7"), "4.2.7")
        self.assertEqual(clean_version("~> 1.2"), "1.2")
        self.assertEqual(clean_version("v4.39.5"), "4.39.5")
        self.assertEqual(clean_version("3.1.4."), "3.1.4")

    def test_rejects_non_versions(self):
        self.assertIsNone(clean_version("8fccf15"))  # git digest
        self.assertIsNone(clean_version("latest"))
        self.assertIsNone(clean_version(""))
        self.assertIsNone(clean_version(None))


class StripDetailsTests(unittest.TestCase):
    def test_removes_nested_details(self):
        body = "keep1 <details><summary>x</summary>Bump a from 1 to 2 <details>inner</details> more</details> keep2"
        self.assertNotIn("Bump a", strip_details(body))
        self.assertIn("keep1", strip_details(body))
        self.assertIn("keep2", strip_details(body))


class DependabotTests(unittest.TestCase):
    def test_single_update(self):
        parsed = load("dependabot_single")
        self.assertEqual(as_tuples(parsed), [("minimatch", "11.0.8", "11.0.10", ("npm",))])
        self.assertEqual(parsed.updates[0].raw_ecosystem, "npm_and_yarn")

    def test_grouped_update_reads_each_dependency(self):
        parsed = load("dependabot_grouped_actions")
        self.assertEqual(len(parsed.updates), 4)
        self.assertIn(("ossf/scorecard-action", "2.5.0", "2.6.0", ("actions",)), as_tuples(parsed))
        # Release notes inside <details> mention other versions; they must not become updates.
        self.assertTrue(all(u.ecosystems == ("actions",) for u in parsed.updates))

    def test_removed_dependency_is_not_an_update(self):
        parsed = load("dependabot_multi")
        self.assertEqual(as_tuples(parsed), [("@angular-devkit/build-angular", "0.900.7", "22.3.0", ("npm",))])

    def test_security_footer_detected(self):
        self.assertTrue(load("dependabot_multi").bot_security_marker)
        self.assertFalse(load("dependabot_grouped_actions").bot_security_marker)

    def test_title_fallback_when_body_missing(self):
        parsed = parse_pr("dependabot", "Bump tar-fs from 3.1.0 to 3.1.4 in /js", None,
                          "dependabot/npm_and_yarn/js/tar-fs-3.1.4", [])
        self.assertEqual(as_tuples(parsed), [("tar-fs", "3.1.0", "3.1.4", ("npm",))])

    def test_unmapped_ecosystem(self):
        parsed = parse_pr("dependabot", "Bump node from 20 to 22", None, "dependabot/docker/node-22", [])
        self.assertEqual(parsed.unmapped_ecosystem, "docker")
        self.assertEqual(parsed.updates[0].ecosystems, ())


class RenovateTests(unittest.TestCase):
    def test_badge_table_and_truncation(self):
        parsed = load("renovate_badges_truncated")
        self.assertTrue(parsed.body_truncated)
        self.assertGreater(len(parsed.updates), 20)
        self.assertIn(("@babel/parser", "7.29.15", "7.29.17", ("npm",)), as_tuples(parsed))
        self.assertTrue(all(u.ecosystem_source == "badge" for u in parsed.updates))

    def test_table_without_badges_uses_changed_files(self):
        parsed = load("renovate_cargo_no_badges")
        self.assertEqual(
            as_tuples(parsed),
            [("jiff", "0.2.45", "0.2.46", ("rust",)), ("trybuild", "1.0.122", "1.0.125", ("rust",))],
        )

    def test_security_pr(self):
        parsed = load("renovate_security_pypi")
        self.assertTrue(parsed.bot_security_marker)
        self.assertIn(("dnspython", "2.8.0", "2.9.2", ("pip",)), as_tuples(parsed))
        self.assertIn("GHSA-45c3-73f7-pv4m", parsed.ghsa_ids_in_body)

    def test_old_arrow_and_action_type_column(self):
        body = (
            "This PR contains the following updates:\n\n"
            "| Package | Type | Update | Change |\n|---|---|---|---|\n"
            "| [actions/checkout](https://github.com/actions/checkout) | action | major | `v3` -> `v4` |\n"
            "| [lodash](https://lodash.com) | dependencies | patch | `4.17.20` -> `4.17.21` |\n"
        )
        parsed = parse_pr("renovate", "Update deps", body, "renovate/all", ["package.json"])
        self.assertEqual(
            as_tuples(parsed),
            [("actions/checkout", "3", "4", ("actions",)), ("lodash", "4.17.20", "4.17.21", ("npm",))],
        )

    def test_digest_updates_are_skipped(self):
        body = "| Package | Change |\n|---|---|\n| actions/setup-node | `a1b2c3d` → `8fccf15` |\n"
        self.assertEqual(parse_pr("renovate", "digest", body, "renovate/x", []).updates, [])


if __name__ == "__main__":
    unittest.main()
