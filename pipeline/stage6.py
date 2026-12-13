"""Stage 6: random sample for manual validation.

What this stage does
--------------------
The language criterion is automatic: it uses GitHub's count of code bytes per language. To
check that it really picks out JavaScript and Python projects, this stage picks
MANUAL_SAMPLE final repos at random and writes them to manual_check.csv. A person then opens
each repo and fills in the empty is_js_or_python_project column by hand.

Input:  the final repos (stage4.final_repos).
Output: manual_check.csv, with an empty column for the answers.

It refuses to run if a manual_check.csv already exists, so it can never overwrite answers
someone has already filled in.
"""
import random

from . import config as C
from .stage4 import final_repos, find_output, out_dir, write

# Columns of manual_check.csv. is_js_or_python_project is left empty, for the person checking.
FIELDS = ["repo_id", "name", "url", "primary_language", "top5_languages", "description",
          "is_js_or_python_project"]


def run(db):
    """Run Stage 6: write a random sample of final repos to manual_check.csv."""
    if find_output("manual_check.csv"):
        raise SystemExit("%s exists and may hold your answers; move it first."
                         % find_output("manual_check.csv"))
    final = list(final_repos(db))
    if not final:
        raise SystemExit("No final repos: run stage4 first.")
    # Fixed seed (config.SEED): the same repos are picked every time.
    picked = random.Random(C.SEED).sample(final, min(C.MANUAL_SAMPLE, len(final)))
    write("manual_check.csv", FIELDS, [
        {**{k: r[k] for k in FIELDS if k in r}, "url": "https://github.com/" + r["name"],
         "is_js_or_python_project": ""} for r in picked])
    print("Wrote %d repos to %s" % (len(picked), out_dir() / "manual_check.csv"))
