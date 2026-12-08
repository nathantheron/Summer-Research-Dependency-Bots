"""Work out which packages a bot PR updates, and from/to which versions.

Formats were checked against real PRs in December 2026:

Dependabot
  branch  dependabot/<package-manager>/<...>     e.g. dependabot/npm_and_yarn/js/tar-fs-3.1.4
  single  "Bumps [tar-fs](https://...) from 3.1.0 to 3.1.4."
  grouped "Updates `github/codeql-action/init` from 4.39.1 to 4.39.5"
  title   "Bump tar-fs from 3.1.0 to 3.1.4 in /js"
  marker  footer "You can disable automated security fix PRs for this repo ..."
          (undocumented; seen only on PRs fixing a known advisory, small sample)

Renovate
  table   "| Package | Change | ... |" with change cells like "`7.29.16` → `7.29.17`"
          (older PRs use "->"); column order varies between repositories.
  source  Mend badge URLs ".../badges/confidence/<datasource>/<pkg>/<from>/<to>" and
          "renovatebot.com/diffs/<datasource>/..." links give the datasource.
  marker  "[SECURITY]" title suffix (default vulnerabilityAlerts.commitMessageSuffix).

Limitations: versions come from the PR text, not from the lockfile, so updates of
transitive dependencies that only change a lockfile are missed, and Renovate range
updates (e.g. ^1.2.3 -> ^1.2.4) use the range's lower bound as the version.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .ecosystems import (
    DEPENDABOT_DIR_TO_GHAD,
    RENOVATE_ACTION_TYPES,
    RENOVATE_DATASOURCE_TO_GHAD,
    ecosystems_from_files,
)

DEPENDABOT_SECURITY_FOOTER = "disable automated security fix PRs"
_ZERO_WIDTH = re.compile(r"[​‌‍﻿]|&#8203;")
_HEX_DIGEST = re.compile(r"^[0-9a-f]{7,64}$")
_CVE = re.compile(r"\bCVE-\d{4}-\d{4,}\b")
_GHSA = re.compile(r"\bGHSA(?:-[23456789cfghjmpqrvwx]{4}){3}\b")


@dataclass
class Update:
    package: str
    old_version: str
    new_version: str
    ecosystems: tuple[str, ...]  # GHAD ecosystems to check; usually one
    ecosystem_source: str  # where the ecosystem came from (branch, badge, files, ...)
    raw_ecosystem: str | None = None  # bot's own name, e.g. npm_and_yarn or pypi


@dataclass
class ParsedPR:
    bot: str
    updates: list[Update] = field(default_factory=list)
    bot_security_marker: bool = False
    cve_ids_in_body: list[str] = field(default_factory=list)
    ghsa_ids_in_body: list[str] = field(default_factory=list)
    body_truncated: bool = False
    unmapped_ecosystem: str | None = None  # set when the ecosystem has no GHAD equivalent


def clean_version(text: str | None) -> str | None:
    """Turn '`^7.29.16`', 'v1.2.3', '==4.2.7' into a bare version; None if not a version."""
    if not text:
        return None
    value = _ZERO_WIDTH.sub("", text).strip().strip("`").strip()
    value = value.rstrip(".,;:)")
    value = re.sub(r"^(?:\^|~>|~=|~|===|==|>=|<=|=|>|<)\s*", "", value)
    value = value.split()[0] if value.split() else ""
    if value[:1] in ("v", "V") and value[1:2].isdigit():
        value = value[1:]
    if not value or not value[0].isdigit():
        return None
    if _HEX_DIGEST.match(value) and "." not in value:
        return None  # a git digest, not a version
    return value


def _clean_name(text: str) -> str:
    return _ZERO_WIDTH.sub("", text).strip().strip("`").strip()


def _ids_in(body: str) -> tuple[list[str], list[str]]:
    return sorted(set(_CVE.findall(body))), sorted(set(_GHSA.findall(body)))


_DETAILS_TAG = re.compile(r"<details\b[^>]*>|</details\s*>", re.IGNORECASE)


def strip_details(body: str) -> str:
    """Drop everything inside <details> blocks (nesting-aware).

    Both bots put copied release notes and commit lists inside <details>. Those
    often contain lines like "Bump foo from 1.0 to 1.1" from the dependency's own
    history, which must not be read as the bot's update.
    """
    out: list[str] = []
    depth = 0
    pos = 0
    for match in _DETAILS_TAG.finditer(body):
        if depth == 0:
            out.append(body[pos:match.start()])
        if match.group(0).lower().startswith("<details"):
            depth += 1
        elif depth > 0:
            depth -= 1
        pos = match.end()
    if depth == 0:
        out.append(body[pos:])
    return "\n".join(out)


# ---------------------------------------------------------------------------- Dependabot
_DB_UPDATES = re.compile(r"Updates `([^`]+)` from (\S+) to (\S+)")
_DB_BUMPS_LINK = re.compile(r"Bumps \[([^\]]+)\]\([^)]*\) from (\S+) to (\S+)")
_DB_BUMPS_PLAIN = re.compile(r"Bumps ([^\s\[]+) from (\S+) to (\S+)")
_DB_TITLE = re.compile(r"[Bb]ump (\S+) from (\S+) to (\S+)")


def parse_dependabot(title: str, body: str | None, head_ref: str, files: list[str]) -> ParsedPR:
    body = body or ""
    result = ParsedPR(bot="dependabot")
    result.bot_security_marker = DEPENDABOT_SECURITY_FOOTER in body
    result.cve_ids_in_body, result.ghsa_ids_in_body = _ids_in(body)

    parts = head_ref.split("/")
    pm = parts[1] if len(parts) > 2 and parts[0] == "dependabot" else None
    if pm is not None and pm in DEPENDABOT_DIR_TO_GHAD:
        eco = DEPENDABOT_DIR_TO_GHAD[pm]
        ecosystems: tuple[str, ...] = (eco,) if eco else ()
        source = "branch"
        if eco is None:
            result.unmapped_ecosystem = pm
    else:
        ecosystems = tuple(sorted(ecosystems_from_files(files)))
        source = "files"
        if not ecosystems:
            result.unmapped_ecosystem = pm or "unknown"

    seen: set[tuple[str, str, str]] = set()
    candidates: list[tuple[str, str, str]] = []
    own_text = strip_details(body)
    for pattern in (_DB_UPDATES, _DB_BUMPS_LINK, _DB_BUMPS_PLAIN):
        candidates.extend(pattern.findall(own_text))
    if not candidates:
        candidates.extend(_DB_TITLE.findall(title))

    for name, old, new in candidates:
        name = _clean_name(name)
        old_v, new_v = clean_version(old), clean_version(new)
        if not name or not old_v or not new_v or old_v == new_v:
            continue
        key = (name, old_v, new_v)
        if key in seen:
            continue
        seen.add(key)
        result.updates.append(Update(name, old_v, new_v, ecosystems, source, pm))
    return result


# ---------------------------------------------------------------------------- Renovate
_MD_LINK_TEXT = re.compile(r"\[([^\]]+)\]\(")
_BADGE_DATASOURCE = re.compile(r"/badges/(?:age|confidence|adoption|compatibility)/([^/\s)]+)/")
_DIFFS_DATASOURCE = re.compile(r"renovatebot\.com/diffs/([^/\s)]+)/")
_BACKTICKS = re.compile(r"`([^`]+)`")
_ARROW = re.compile(r"\s*(?:→|->|&rarr;)\s*")


def _split_row(line: str) -> list[str]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|"):
        line = line[:-1]
    return [cell.strip() for cell in line.split("|")]


def _renovate_tables(body: str) -> list[tuple[list[str], list[list[str]]]]:
    """Return (header, rows) for every markdown table with Package and Change columns."""
    tables = []
    lines = body.splitlines()
    i = 0
    while i < len(lines) - 1:
        if lines[i].lstrip().startswith("|") and re.match(r"^\s*\|?\s*:?-{3,}", lines[i + 1]):
            header = [_clean_name(re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", c)).lower() for c in _split_row(lines[i])]
            rows = []
            j = i + 2
            while j < len(lines) and lines[j].lstrip().startswith("|"):
                rows.append(_split_row(lines[j]))
                j += 1
            if "package" in header and "change" in header:
                tables.append((header, rows))
            i = j
        else:
            i += 1
    return tables


def _change_versions(cell: str) -> tuple[str | None, str | None]:
    ticks = _BACKTICKS.findall(cell)
    if len(ticks) >= 2:
        return clean_version(ticks[0]), clean_version(ticks[1])
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", cell)
    parts = _ARROW.split(text)
    if len(parts) == 2:
        return clean_version(parts[0]), clean_version(parts[1])
    return None, None


def parse_renovate(title: str, body: str | None, head_ref: str, files: list[str]) -> ParsedPR:
    body = body or ""
    result = ParsedPR(bot="renovate")
    result.bot_security_marker = "[security]" in title.lower()
    result.cve_ids_in_body, result.ghsa_ids_in_body = _ids_in(body)
    result.body_truncated = "body was truncated" in body.lower()
    file_ecos = tuple(sorted(ecosystems_from_files(files)))

    seen: set[tuple[str, str, str, tuple[str, ...]]] = set()
    unmapped: str | None = None
    for header, rows in _renovate_tables(strip_details(body)):
        col = {name: idx for idx, name in enumerate(header)}
        for row in rows:
            if len(row) < len(header):
                continue
            pkg_cell = row[col["package"]]
            link = _MD_LINK_TEXT.search(pkg_cell)
            name = _clean_name(link.group(1) if link else pkg_cell)
            old_v, new_v = _change_versions(row[col["change"]])
            if not name or not old_v or not new_v or old_v == new_v:
                continue

            row_text = " ".join(row)
            ds_match = _BADGE_DATASOURCE.search(row_text) or _DIFFS_DATASOURCE.search(row_text)
            dep_type = row[col["type"]].strip().lower() if "type" in col else ""
            if ds_match:
                datasource = ds_match.group(1).lower()
                eco = RENOVATE_DATASOURCE_TO_GHAD.get(datasource)
                ecosystems: tuple[str, ...] = (eco,) if eco else ()
                source, raw = "badge", datasource
                if eco is None:
                    unmapped = datasource
            elif dep_type in RENOVATE_ACTION_TYPES:
                ecosystems, source, raw = ("actions",), "type-column", dep_type
            else:
                ecosystems, source, raw = file_ecos, "files", None
                if not ecosystems:
                    unmapped = "unknown"

            key = (name, old_v, new_v, ecosystems)
            if key in seen:
                continue
            seen.add(key)
            result.updates.append(Update(name, old_v, new_v, ecosystems, source, raw))
    if not result.updates and unmapped:
        result.unmapped_ecosystem = unmapped
    return result


def parse_pr(bot: str, title: str, body: str | None, head_ref: str, files: list[str]) -> ParsedPR:
    if bot == "dependabot":
        return parse_dependabot(title, body, head_ref, files)
    if bot == "renovate":
        return parse_renovate(title, body, head_ref, files)
    raise ValueError(f"Unknown bot: {bot}")
