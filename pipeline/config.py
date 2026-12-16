"""Every study parameter lives here. Changing one changes the dataset."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# Each study window gets its own data folder (state.db, runs/, snapshots/); a state.db only
# ever holds one window (see db.check_window). data/ holds the earlier 2025-01-01..2026-11-30
# collection. PIPELINE_DATA=<folder> (relative to the repo root, or absolute) picks another.
DATA_FOLDER = "data-2024-2026"
DATA = ROOT / os.environ.get("PIPELINE_DATA", DATA_FOLDER)
# Shared by every data folder, so all of them match against the same pinned snapshot.
ADVISORY_DB = ROOT / "data" / "advisory-database"   # pinned clone of github/advisory-database
RUNS = "runs"   # each run's CSVs go to DATA/runs/<UTC time>_<command>/, never overwritten
OUT = None      # this run's folder, set by __main__; None = DATA (tests, imports)

# Window: PR createdAt in [START, END_EXCLUSIVE), UTC, PRs in any state; covers
# 2024-01-01..2026-11-30. FIRST_MONTH..LAST_MONTH are the GH Archive months Stage 1 reads.
START = "2024-01-01T00:00:00Z"
END_EXCLUSIVE = "2026-12-01T00:00:00Z"
FIRST_MONTH, LAST_MONTH = "202401", "202611"

# Criteria (the only ones applied):
#   not a fork, not archived; >= 10 stars; created before 2024-01-01; last commit on the
#   default branch on/after 2026-10-30 (one month before collection ends, 2026-11-30);
#   GitHub primary language Python; >= 50 merged PRs from one bot, opened in the window,
#   that touch Python dependency files;
#   median >= 1 normal (non-bot) commit per week; >= 100 commits on the default branch,
#   all time; more than 2 human contributors.
MIN_STARS = 10
PRIMARY_LANGUAGES = {"Python": "python"}     # GitHub's primaryLanguage, nothing else
CREATED_BEFORE = "2024-01-01T00:00:00Z"      # repo createdAt < this
LAST_COMMIT_AFTER = "2026-10-30T00:00:00Z"   # newest commit on the default branch >= this
# Median *normal* commits per week on the default branch, over the full 7-day weeks from
# START that end before END_EXCLUSIVE: 152 weeks, 2024-01-01 (a Monday) .. 2026-11-29. The
# leftover day (2026-11-30) is not a week of its own. Normal = not authored by a bot: each
# week's count minus the commits authored by BOT_COMMIT_EMAILS.
MIN_MEDIAN_WEEKLY_COMMITS = 0
# Commit author emails of bots (GitHub's noreply address of each bot account, plus older
# addresses Dependabot and Renovate used). Squash-merged bot PRs keep the bot as author.
BOT_COMMIT_EMAILS = (
    "49699333+dependabot[bot]@users.noreply.github.com",
    "27856297+dependabot-preview[bot]@users.noreply.github.com",
    "support@dependabot.com",
    "29139614+renovate[bot]@users.noreply.github.com",
    "bot@renovateapp.com",
    "41898282+github-actions[bot]@users.noreply.github.com",
    "66853113+pre-commit-ci[bot]@users.noreply.github.com",
)
MIN_TOTAL_COMMITS = 100                      # commits on the default branch, all time
MIN_BOT_PRS = 30
          # merged PRs from one bot, opened in the window, touching Python deps
# "More than 2" human contributors: distinct commit authors on the default branch, authored
# in the window, identities merged by email/name, bots removed (see contributors.py).
MIN_HUMAN_CONTRIBUTORS = 3
GIT_TIMEOUT = 600         # seconds for one git clone / git log (Stage 3 contributors)

JS_FILES = {"package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml"}
PY_FILES = {"pyproject.toml", "setup.py", "setup.cfg", "Pipfile",
            "Pipfile.lock", "poetry.lock", "uv.lock"}
PY_GLOBS = ("requirements*.txt",)

BOTS = {"dependabot": "dependabot[bot]", "renovate": "renovate[bot]"}

SEED = 20261202
GRAPHQL_BATCH = 25
WEEKS_PER_QUERY = 26      # weeks per GraphQL query (Stage 3, 2 counts each); halved on failure
PR_PAGE = 100
FILES_BATCH = 20
WORKERS = 4               # concurrent requests
NETWORK_PATIENCE = 1800   # seconds to wait for a lost connection before giving up
QUICK_CHUNK = 2500        # candidates per chunk in quick mode
QUICK_ID_CHECK = 100
STATS_ROUNDS = 8          # passes over repos that keep answering 202
RECALL_DAYS = 30
RECALL_WINDOW_MINUTES = 10
MANUAL_SAMPLE = 50
HARD_MAX_BYTES = 1024 ** 4        # refuse any Stage 1 query above 1 TiB
USD_PER_TIB = 6.25                # on-demand list price; check your region
