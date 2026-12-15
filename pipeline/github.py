"""GitHub client: one token, few workers, honours primary/secondary limits."""
import os
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from itertools import islice

import requests

from . import config as C

API = "https://api.github.com"


class GraphQLError(Exception):
    """Query failed as a whole (timeout, 5xx, too complex); try a smaller one."""


class Deadline(Exception):
    """The time budget is used up (or a rate-limit wait would exceed it)."""


def pmap(fn, items, workers=None):
    """Yield fn(x) as calls finish. Callers write to SQLite only from the main thread."""
    workers = workers or C.WORKERS
    it = iter(items)
    with ThreadPoolExecutor(workers) as ex:
        live = {ex.submit(fn, x) for x in islice(it, workers * 2)}
        try:
            while live:
                done, live = wait(live, return_when=FIRST_COMPLETED)
                error = None
                for f in done:              # keep finished work before re-raising
                    if f.exception():
                        error = f.exception()
                    else:
                        yield f.result()
                if error:
                    raise error
                live |= {ex.submit(fn, x) for x in islice(it, len(done))}
        finally:
            for f in live:
                f.cancel()


def load_token(env_file=".env"):
    """GITHUB_TOKEN / GH_TOKEN from the environment, else from .env (KEY=... or export KEY=...)."""
    for name in ("GITHUB_TOKEN", "GH_TOKEN"):
        if os.environ.get(name, "").strip():
            return os.environ[name].strip()
    if os.path.exists(env_file):
        with open(env_file, encoding="utf-8") as f:
            for line in f:
                key, sep, value = line.strip().partition("=")
                key = key.strip().removeprefix("export ").strip()
                if sep and key in ("GITHUB_TOKEN", "GH_TOKEN") and value.strip():
                    return value.strip().strip('"').strip("'")
    return None


class GitHub:
    def __init__(self, token=None, session=None, sleep=time.sleep):
        token = token or load_token()
        if not token:
            raise SystemExit("Set GITHUB_TOKEN (a token with public read access), "
                             "in the environment or in .env.")
        self.s = session or requests.Session()
        self.s.headers.update({"Authorization": "Bearer " + token,
                               "Accept": "application/vnd.github+json",
                               "X-GitHub-Api-Version": "2022-11-28",
                               "User-Agent": "msr-dependency-bots"})
        self._sleep = sleep
        self.deadline = None      # epoch seconds; None = no limit
        self.blocked = {}         # resource -> epoch until which all workers wait
        self.remaining = {}       # resource -> requests/points left this hour

    def pause(self, seconds):
        if self.deadline and time.time() + seconds > self.deadline:
            raise Deadline()
        if seconds > 0:
            self._sleep(seconds)

    def _send(self, method, url, resource, retries=6, **kw):
        limited = failures = 0
        offline_since = None      # first failed connection of the current outage
        while True:
            left = self.blocked.get(resource, 0) - time.time()
            if left > 0:
                print("  %s limit: waiting %.0fs" % (resource, left), flush=True)
                self.pause(left + 2)
            self.pause(0)
            try:
                r = self.s.request(method, url, timeout=60, **kw)
            except (requests.ConnectionError, requests.Timeout):
                # No connection (Wi-Fi dropped, laptop woke up, DNS down): keep waiting, up
                # to NETWORK_PATIENCE seconds in all, instead of ending the run.
                failures += 1
                now_ = time.time()
                if offline_since is None:
                    offline_since = now_
                    print("  network unreachable; waiting up to %d min for it to come back"
                          % (C.NETWORK_PATIENCE // 60), flush=True)
                if now_ - offline_since > C.NETWORK_PATIENCE:
                    raise
                self.pause(min(2 ** failures, 60))
                continue
            h = r.headers
            if "x-ratelimit-remaining" in h:
                self.remaining[resource] = int(h["x-ratelimit-remaining"])
            exhausted = h.get("x-ratelimit-remaining") == "0"
            if exhausted:
                self.blocked[resource] = float(h.get("x-ratelimit-reset", 0))
            if r.status_code == 401:
                raise SystemExit("GitHub rejected GITHUB_TOKEN (401).")
            if r.status_code in (403, 429):
                secondary = "retry-after" in h or "secondary rate" in r.text.lower()
                if r.status_code == 429 or secondary or exhausted:
                    limited += 1
                    if limited > 10:
                        raise RuntimeError("Still rate limited after 10 waits: " + url)
                    delay = 0
                    if "retry-after" in h:
                        delay = float(h["retry-after"]) + 1
                    elif not exhausted:
                        delay = min(60 * 2 ** (limited - 1), 900)
                    if delay:             # make the other workers wait too
                        self.blocked[resource] = max(self.blocked.get(resource, 0),
                                                     time.time() + delay)
                        self.pause(delay)
                    continue
            if r.status_code >= 500:
                failures += 1
                if failures > retries:
                    return r
                self.pause(min(2 ** failures, 60))
                continue
            return r

    def rest(self, path, resource="core", **params):
        return self._send("GET", API + path, resource, params=params)

    def rest_all(self, path, **params):
        """Every item of a REST list endpoint, following Link: rel="next"."""
        url, kw = API + path, {"params": params}
        while url:
            r = self._send("GET", url, "core", **kw)
            if r.status_code != 200:
                raise RuntimeError("GET %s -> HTTP %s: %s" % (r.url, r.status_code, r.text[:300]))
            yield from r.json()
            url, kw = r.links.get("next", {}).get("url"), {}

    def graphql(self, query, variables=None):
        """Returns (data, {alias: error type}). Raises GraphQLError if no data."""
        for _ in range(10):
            r = self._send("POST", API + "/graphql", "graphql", retries=2,
                           json={"query": query, "variables": variables or {}})
            if r.status_code != 200:
                raise GraphQLError("HTTP %s" % r.status_code)
            body = r.json()
            errors = body.get("errors") or []
            if any(e.get("type") == "RATE_LIMITED" for e in errors):
                if self.blocked.get("graphql", 0) <= time.time():
                    self.pause(60)
                continue
            if body.get("data") is None:
                raise GraphQLError(str(errors)[:300])
            by_alias = {}
            for e in errors:
                key = ".".join(str(p) for p in e.get("path") or ["?"])
                by_alias[key] = e.get("type", "UNKNOWN")
            return body["data"], by_alias
        raise RuntimeError("GraphQL still rate limited after 10 waits")
