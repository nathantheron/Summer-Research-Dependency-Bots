"""Stage 6: random sample for manual validation."""
import random

from . import config as C
from .stage4 import final_repos, find_output, out_dir, write

FIELDS = ["repo_id", "name", "url", "primary_language", "top5_languages", "description",
          "is_js_or_python_project"]


def run(db):
    if find_output("manual_check.csv"):
        raise SystemExit("%s exists and may hold your answers; move it first."
                         % find_output("manual_check.csv"))
    final = list(final_repos(db))
    if not final:
        raise SystemExit("No final repos: run stage4 first.")
    picked = random.Random(C.SEED).sample(final, min(C.MANUAL_SAMPLE, len(final)))
    write("manual_check.csv", FIELDS, [
        {**{k: r[k] for k in FIELDS if k in r}, "url": "https://github.com/" + r["name"],
         "is_js_or_python_project": ""} for r in picked])
    print("Wrote %d repos to %s" % (len(picked), out_dir() / "manual_check.csv"))
