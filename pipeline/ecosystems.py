"""Map bot-specific package-manager names to GitHub Advisory Database ecosystems.

GHAD ecosystem names (from the REST docs for GET /advisories):
rubygems, npm, pip, maven, nuget, composer, go, rust, erlang, actions, pub, other, swift.
Anything that maps to None (e.g. Docker images) has no GHAD advisories.
"""

from __future__ import annotations

import re

# Second part of a Dependabot branch name: dependabot/<this>/...
DEPENDABOT_DIR_TO_GHAD: dict[str, str | None] = {
    "npm_and_yarn": "npm",
    "bun": "npm",
    "pip": "pip",
    "uv": "pip",
    "pipenv": "pip",
    "poetry": "pip",
    "pip_compile": "pip",
    "maven": "maven",
    "gradle": "maven",
    "nuget": "nuget",
    "dotnet_sdk": None,
    "bundler": "rubygems",
    "go_modules": "go",
    "gomod": "go",
    "cargo": "rust",
    "composer": "composer",
    "hex": "erlang",
    "mix": "erlang",
    "pub": "pub",
    "swift": "swift",
    "github_actions": "actions",
    "docker": None,
    "docker_compose": None,
    "terraform": None,
    "elm": None,
    "submodules": None,
    "gitsubmodule": None,
    "devcontainers": None,
    "helm": None,
}

# Renovate datasource, as it appears in Mend badge URLs and renovatebot.com/diffs links.
RENOVATE_DATASOURCE_TO_GHAD: dict[str, str | None] = {
    "npm": "npm",
    "pypi": "pip",
    "maven": "maven",
    "nuget": "nuget",
    "rubygems": "rubygems",
    "go": "go",
    "crate": "rust",
    "packagist": "composer",
    "hex": "erlang",
    "dart": "pub",
    "github-tags": "actions",
    "github-runners": None,
    "github-digest": None,
    "docker": None,
    "helm": None,
    "node-version": None,
    "python-version": None,
    "golang-version": None,
}

# Renovate "Type" column values that mean a GitHub Actions dependency.
RENOVATE_ACTION_TYPES = {"action", "uses-with"}

# Changed-file patterns -> ecosystem (used when the PR text doesn't say).
_FILE_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(^|/)(package\.json|package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|pnpm-workspace\.yaml|bun\.lockb?)$"), "npm"),
    (re.compile(r"(^|/)(requirements[^/]*\.(txt|in)|pyproject\.toml|poetry\.lock|Pipfile(\.lock)?|uv\.lock|setup\.py|setup\.cfg|pdm\.lock)$"), "pip"),
    (re.compile(r"(^|/)(pom\.xml|build\.gradle(\.kts)?|settings\.gradle(\.kts)?|gradle\.lockfile|libs\.versions\.toml)$"), "maven"),
    (re.compile(r"(^|/)([^/]+\.(csproj|fsproj|vbproj)|packages\.config|Directory\.Packages\.props|Directory\.Build\.props|packages\.lock\.json)$"), "nuget"),
    (re.compile(r"(^|/)(Gemfile(\.lock)?|[^/]+\.gemspec)$"), "rubygems"),
    (re.compile(r"(^|/)(go\.mod|go\.sum)$"), "go"),
    (re.compile(r"(^|/)(Cargo\.toml|Cargo\.lock)$"), "rust"),
    (re.compile(r"(^|/)(composer\.json|composer\.lock)$"), "composer"),
    (re.compile(r"(^|/)(mix\.exs|mix\.lock|rebar\.config|rebar\.lock)$"), "erlang"),
    (re.compile(r"(^|/)(pubspec\.yaml|pubspec\.lock)$"), "pub"),
    (re.compile(r"(^|/)(Package\.swift|Package\.resolved)$"), "swift"),
    (re.compile(r"(^|/)\.github/workflows/[^/]+\.ya?ml$|(^|/)action\.ya?ml$"), "actions"),
]


def ecosystems_from_files(paths: list[str]) -> set[str]:
    found: set[str] = set()
    for path in paths:
        for pattern, eco in _FILE_RULES:
            if pattern.search(path):
                found.add(eco)
    return found
