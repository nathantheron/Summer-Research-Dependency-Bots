"""Version ordering per ecosystem, and whether a version lies in an advisory's ranges.

Ranges are OSV intervals [introduced, fixed, last_affected]: affected from
`introduced` ("0" = the first version) up to, not including, `fixed`, or up to and
including `last_affected`; None leaves that end open. Each ecosystem orders versions
by its own rules:
  pip       PEP 440 (packaging.version), so 1.0rc1 < 1.0 < 1.0.post1
  rubygems  Gem::Version: dot/letter segments, a letter segment marks a pre-release
  maven     Maven's ComparableVersion, simplified: alpha < beta < milestone < rc <
            snapshot < release < sp, then other qualifiers, then numbers
  others    SemVer 2 (npm, crates, nuget, go, composer, ...): numeric parts, then
            pre-release identifiers, build metadata ignored; an x or * part counts
            as 0 (14.x is read as 14.0.0, as the REST API reads it)

key(eco, v) returns a sortable key, or None when v is not a version of that kind.
"""

from __future__ import annotations

import functools
import re

from packaging.version import InvalidVersion, Version

_OPS = ("<=", ">=", "!=", "==", "<", ">", "=")


def _semver(v: str, ignore_case: bool = False):
    v = v.strip().lstrip("=v").strip()
    v = v.split("+", 1)[0]
    main, _, pre = v.partition("-")
    nums = ["0" if n in ("x", "X", "*") else n for n in main.split(".")]   # 14.x -> 14.0.0, as GitHub reads it
    if not nums or not all(n.isdigit() for n in nums):
        return None
    nums = [int(n) for n in nums] + [0] * max(0, 4 - len(nums))
    if not pre:
        return (tuple(nums), (1,))
    ids = []
    for p in pre.split("."):
        p = p.lower() if ignore_case else p
        ids.append((0, int(p), "") if p.isdigit() else (1, 0, p))
    return (tuple(nums), (0, tuple(ids)))


def _pep440(v: str):
    try:
        return Version(v.strip())
    except InvalidVersion:
        return None


@functools.total_ordering
class _Padded:
    """Segments compared in order, the shorter list padded with `pad`."""

    def __init__(self, segments, pad):
        self.s, self.pad = segments, pad

    def _cmp(self, other):
        n = max(len(self.s), len(other.s))
        a = self.s + [self.pad] * (n - len(self.s))
        b = other.s + [other.pad] * (n - len(other.s))
        return (a > b) - (a < b)

    def __eq__(self, other):
        return self._cmp(other) == 0

    def __lt__(self, other):
        return self._cmp(other) < 0


def _gem(v: str):
    v = v.strip()
    if not re.fullmatch(r"[0-9]+(?:[.-]?[0-9A-Za-z]+)*", v):
        return None
    segs = [(1, int(s), "") if s.isdigit() else (0, 0, s)
            for s in re.findall(r"[0-9]+|[A-Za-z]+", v)]
    return _Padded(segs, (1, 0, ""))


_MAVEN_RANK = {"alpha": 0, "a": 0, "beta": 1, "b": 1, "milestone": 2, "m": 2,
               "rc": 3, "cr": 3, "snapshot": 4}
_MAVEN_RELEASE = {"", "ga", "final", "release"}


def _maven(v: str):
    v = v.strip().lower()
    if not v or not re.fullmatch(r"[0-9a-z.\-_]+", v):
        return None
    segs = []
    for tok in re.findall(r"[0-9]+|[a-z]+", v):
        if tok.isdigit():
            segs.append((4, int(tok), ""))
        elif tok in _MAVEN_RELEASE:
            continue
        elif tok in _MAVEN_RANK:
            segs.append((0, _MAVEN_RANK[tok], ""))
        elif tok == "sp":
            segs.append((2, 0, ""))
        else:
            segs.append((3, 0, tok))
    trimmed = []                            # 1.0-alpha == 1-alpha, 1.0.0 == 1: trailing
    for i, seg in enumerate(segs):          # zeros of each run of numbers do not count
        trimmed.append(seg)
        if i + 1 == len(segs) or segs[i + 1][0] != 4:
            while trimmed and trimmed[-1] == (4, 0, "") and len(trimmed) > 1:
                trimmed.pop()
    return _Padded(trimmed, (1, 0, ""))     # release sits between snapshot and sp


def key(ecosystem: str, version: str):
    if not version or not version.strip():
        return None
    if ecosystem == "pip":
        return _pep440(version)
    if ecosystem == "rubygems":
        return _gem(version)
    if ecosystem == "maven":
        return _maven(version)
    return _semver(version, ignore_case=ecosystem == "nuget")


def affected(ecosystem: str, version: str, intervals, versions=()) -> bool | None:
    """Whether version is in any interval or listed version; None if not comparable."""
    k = key(ecosystem, version)
    if k is None:
        return None
    for v in versions:
        kv = key(ecosystem, v)
        if kv is not None and kv == k:
            return True
    unknown = False
    for introduced, fixed, last in intervals:
        bounds = [None if introduced in (None, "0") else key(ecosystem, introduced),
                  None if fixed is None else key(ecosystem, fixed),
                  None if last is None else key(ecosystem, last)]
        if any(b is None and raw not in (None, "0") for b, raw in zip(bounds, (introduced, fixed, last))):
            unknown = True
            continue
        lo, hi, top = bounds
        if (lo is None or k >= lo) and (hi is None or k < hi) and (top is None or k <= top):
            return True
    return None if unknown else False


def _holds(k, op, bound) -> bool:
    return {"<": k < bound, "<=": k <= bound, ">": k > bound, ">=": k >= bound,
            "=": k == bound, "==": k == bound, "!=": k != bound}[op]


def in_range(ecosystem: str, version: str, range_string: str) -> bool | None:
    """Whether version is in the range; None if a version cannot be compared."""
    k = key(ecosystem, version)
    if k is None:
        return None
    for alternative in range_string.split("||"):
        ok = True
        for part in alternative.split(","):
            part = part.strip()
            if not part:
                continue
            op = next((o for o in _OPS if part.startswith(o)), "=")
            bound = key(ecosystem, part[len(op):] if part.startswith(op) else part)
            if bound is None:
                return None
            if not _holds(k, op, bound):
                ok = False
                break
        if ok:
            return True
    return False
