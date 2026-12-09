"""Tests for reading --repo / --repos-file."""

import tempfile
import unittest
from pathlib import Path

from botsec.cli import _explicit_repos, build_parser


def repos_for(filename, content, *extra):
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / filename
        path.write_text(content, encoding="utf-8")
        args = build_parser().parse_args(["collect", "--bot", "either", "--repos-file", str(path), *extra])
        return _explicit_repos(args)


class ReposFileTests(unittest.TestCase):
    def test_text_file_one_name_per_line(self):
        self.assertEqual(repos_for("repos.txt", "# pilot\na/b\n\n c/d \n"), ["a/b", "c/d"])

    def test_csv_name_column(self):
        content = ('repo_id,name,bot,description\n'
                   '1,a/b,both,"Fast, small, tested"\n'
                   '2,c/d,dependabot_only,"multi\nline"\n'
                   '3,,renovate_only,no name\n')
        self.assertEqual(repos_for("final_repos.csv", content), ["a/b", "c/d"])

    def test_csv_repo_column_and_excel_bom(self):
        self.assertEqual(repos_for("x.csv", "﻿repo,stars\na/b,10\n"), ["a/b"])

    def test_csv_without_name_column_fails(self):
        with self.assertRaises(SystemExit) as cm:
            repos_for("x.csv", "repo_id,stars\n1,10\n")
        self.assertIn("found columns: repo_id, stars", str(cm.exception))

    def test_repo_flags_and_file_combined_without_duplicates(self):
        self.assertEqual(repos_for("x.csv", "name\na/b\nc/d\n", "--repo", "a/b"), ["a/b", "c/d"])


if __name__ == "__main__":
    unittest.main()
