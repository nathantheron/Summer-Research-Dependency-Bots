"""Small GitHub API client: token loading, retries and rate-limit waits.

Uses the GraphQL API for searching pull requests (one query returns title, body,
branch, labels, timestamps and changed files) and the REST API for the GitHub
Advisory Database (GET /advisories).
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any, Iterator

import requests

API = "https://api.github.com"
GRAPHQL_URL = API + "/graphql"

log = logging.getLogger(__name__)


class GitHubError(RuntimeError):
    pass


def load_token(env_file: Path = Path(".env")) -> str | None:
    """Read a token from GITHUB_TOKEN / GH_TOKEN, or from a local .env file."""
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        value = os.environ.get(name)
        if value and value.strip():
            return value.strip()
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            if key.strip() in ("GITHUB_TOKEN", "GH_TOKEN") and value.strip():
                return value.strip().strip('"').strip("'")
    return None


class GitHubClient:
    def __init__(self, token: str | None, max_retries: int = 8, timeout: int = 90):
        if not token:
            raise GitHubError(
                "No GitHub token found. Create a token (read-only access to public "
                "repositories is enough) and put it in the GITHUB_TOKEN environment "
                "variable or in a .env file as GITHUB_TOKEN=..."
            )
        self.max_retries = max_retries
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "botsec-research-pipeline",
            }
        )

    # ------------------------------------------------------------------ low level
    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        for attempt in range(self.max_retries):
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
            except requests.RequestException as exc:
                wait = min(120, 2 ** attempt * 5)
                log.warning("Network error (%s); retrying in %ss", exc, wait)
                time.sleep(wait)
                continue
            if resp.status_code in (403, 429) and _is_rate_limited(resp):
                _sleep_for_rate_limit(resp, attempt)
                continue
            if resp.status_code >= 500:
                wait = min(120, 2 ** attempt * 5)
                log.warning("GitHub returned %s; retrying in %ss", resp.status_code, wait)
                time.sleep(wait)
                continue
            return resp
        raise GitHubError(f"Giving up on {url} after {self.max_retries} attempts")

    # ------------------------------------------------------------------ GraphQL
    def graphql(self, query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
        for attempt in range(self.max_retries):
            resp = self._request("POST", GRAPHQL_URL, json={"query": query, "variables": variables or {}})
            if resp.status_code != 200:
                raise GitHubError(f"GraphQL HTTP {resp.status_code}: {resp.text[:500]}")
            payload = resp.json()
            errors = payload.get("errors") or []
            if not errors:
                return payload["data"]
            types = {e.get("type") for e in errors}
            messages = "; ".join(str(e.get("message")) for e in errors)
            if "RATE_LIMITED" in types:
                _sleep_for_rate_limit(resp, attempt)
                continue
            if "timeout" in messages.lower() or "something went wrong" in messages.lower():
                wait = min(120, 2 ** attempt * 5)
                log.warning("GraphQL transient error (%s); retrying in %ss", messages, wait)
                time.sleep(wait)
                continue
            # Missing repositories etc. come back as NOT_FOUND with partial data.
            if types <= {"NOT_FOUND"} and payload.get("data") is not None:
                return payload["data"]
            raise GitHubError(f"GraphQL error: {messages}")
        raise GitHubError("GraphQL query kept failing after retries")

    # ------------------------------------------------------------------ REST
    def rest_paginate(self, path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """Yield items from a REST list endpoint, following Link: rel="next"."""
        url: str | None = API + path
        first = True
        while url:
            resp = self._request("GET", url, params=params if first else None)
            first = False
            if resp.status_code != 200:
                raise GitHubError(f"GET {resp.url} -> HTTP {resp.status_code}: {resp.text[:300]}")
            data = resp.json()
            if not isinstance(data, list):
                raise GitHubError(f"Expected a list from {resp.url}")
            yield from data
            url = resp.links.get("next", {}).get("url")


def _is_rate_limited(resp: requests.Response) -> bool:
    if resp.status_code == 429:
        return True
    if resp.headers.get("x-ratelimit-remaining") == "0":
        return True
    if "retry-after" in {k.lower() for k in resp.headers}:
        return True
    return "rate limit" in resp.text.lower()


def _sleep_for_rate_limit(resp: requests.Response, attempt: int) -> None:
    retry_after = resp.headers.get("retry-after")
    reset = resp.headers.get("x-ratelimit-reset")
    if retry_after and retry_after.isdigit():
        wait = int(retry_after) + 1
    elif resp.headers.get("x-ratelimit-remaining") == "0" and reset and reset.isdigit():
        wait = max(5, int(reset) - int(time.time()) + 5)
    else:
        # Secondary rate limit without a hint: back off progressively.
        wait = 60 * (attempt + 1)
    log.warning("Rate limited by GitHub; waiting %s seconds", wait)
    time.sleep(wait)
