"""The agent's settings pull: keep this server's Admin Panel Redis current by asking.

Instead of the panel pushing each change to a project on this server
(`POST /sync-redis-data`), the agent asks the panel for the scopes changed since
the last version it wrote, and writes each one with the same call that endpoint
uses (`sync_routes._apply_sync_item`). The cache ends up exactly as a push would
have left it, and the services reading it change nothing.

    GET {DJANGO_API_URL}/api/integration-sync/agent/settings/?since=<cursor>
        X-Agent-Key: <this server's agent key>

Runs beside the log shipping, in its own thread with its own HTTP client: a
failure here delays settings, never logs. Turned on with AGENT_CONFIG_PULL=1, and
only then; the panel also refuses unless the server is switched to pull there.

How it behaves:

- Every AGENT_CONFIG_POLL_SECONDS (5) it asks for what changed after its cursor,
  page by page, and moves the cursor once it has written all of it.
- Every AGENT_CONFIG_FULL_SECONDS (600) it reads everything again. A version is
  drawn before the panel commits the row, so a slow commit can land below a
  cursor already passed; writing a scope twice is harmless.
- The cursor lives in its own key, outside the panel's namespace, so nothing that
  reads the namespace sees it. With no cursor (a new or emptied Redis) the first
  ask is from 0: everything.
- A page that cannot be written is asked for again; an item the library rejects
  as malformed is logged and skipped, so one bad scope cannot stall the rest.
- "Pull is not enabled" from the panel waits AGENT_CONFIG_DISABLED_SECONDS (300);
  a refused key 60 s; anything else backs off with jitter up to five minutes.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import threading
import time
from datetime import datetime, timezone
from typing import Any

import httpx

logger = logging.getLogger("cloudon_admin_integration.settings_pull")

SETTINGS_PATH = "/api/integration-sync/agent/settings/"
AGENT_KEY_HEADER = "X-Agent-Key"
#: Outside the panel's namespace (cloudon:admin_panel:*), on purpose.
CURSOR_KEY = "cloudon:agent:settings_cursor"
PAGE_SIZE = 200
MAX_PAGES_PER_PASS = 1000
MAX_BACKOFF_SECONDS = 300
REFUSED_KEY_RETRY_SECONDS = 60


def _env(name: str, default: str | None = None) -> str | None:
    return (os.getenv(name) or "").strip() or default


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def pull_enabled() -> bool:
    return (_env("AGENT_CONFIG_PULL", "") or "").lower() in {"1", "true", "yes", "on"}


class PullDisabled(Exception):
    """The panel has not switched this server to pull."""


class PullRefused(Exception):
    """The panel does not accept this agent's key."""


class PullUnavailable(Exception):
    def __init__(self, reason: str, retry_after: float | None = None):
        super().__init__(reason)
        self.retry_after = retry_after


class SettingsPuller:
    def __init__(
        self,
        *,
        panel_url: str,
        agent_key: str,
        cache=None,
        admin_client=None,
        http: httpx.Client | None = None,
        poll_seconds: float | None = None,
        full_seconds: float | None = None,
        disabled_seconds: float | None = None,
        timeout_seconds: float = 30.0,
        cursor_key: str = CURSOR_KEY,
    ) -> None:
        self.cursor_key = cursor_key
        self.panel_url = panel_url.rstrip("/")
        self.agent_key = agent_key
        self.http = http or httpx.Client(timeout=timeout_seconds)
        self.poll_seconds = float(poll_seconds if poll_seconds is not None else _env("AGENT_CONFIG_POLL_SECONDS", "5"))
        self.full_seconds = float(full_seconds if full_seconds is not None else _env("AGENT_CONFIG_FULL_SECONDS", "600"))
        self.disabled_seconds = float(
            disabled_seconds if disabled_seconds is not None else _env("AGENT_CONFIG_DISABLED_SECONDS", "300")
        )
        if cache is None or admin_client is None:
            from cloudon_admin_integration.admin_client import AdminPanelClient
            from cloudon_admin_integration.cache import IntegrationCache
            from cloudon_admin_integration.config import IntegrationSettings

            cfg = IntegrationSettings.from_env()
            cache = cache or IntegrationCache(cfg)
            admin_client = admin_client or AdminPanelClient(cfg)
        self.cache = cache
        self.admin_client = admin_client
        self.loop = asyncio.new_event_loop()
        self.stopping = False
        self.failures = 0
        self.last_full_at = 0.0
        self.state: dict[str, Any] = {
            "enabled": True,
            "cursor": None,
            "last_pull_at": None,
            "last_full_at": None,
            "written": 0,
            "skipped": 0,
            "last_error": None,
        }

    # -- Redis, through the library's cache -------------------------------------

    def _run(self, coro):
        return self.loop.run_until_complete(coro)

    def _redis(self):
        if self.cache.redis is None:
            self._run(self.cache.connect())
        return self.cache.redis

    def get_cursor(self) -> int:
        raw = self._run(self._redis().get(self.cursor_key))
        try:
            return max(int(raw or 0), 0)
        except (TypeError, ValueError):
            return 0

    def set_cursor(self, value: int) -> None:
        self._run(self._redis().set(self.cursor_key, int(value)))
        self.state["cursor"] = int(value)

    def apply(self, item: dict[str, Any]) -> bool:
        """Write one scope exactly as POST /sync-redis-data would. False when the library rejects it."""
        from fastapi import HTTPException

        from cloudon_admin_integration.sync_routes import _apply_sync_item

        self._redis()
        try:
            self._run(_apply_sync_item(item, cache=self.cache, admin_client=self.admin_client))
            return True
        except (HTTPException, ValueError, TypeError) as exc:
            # Malformed for the library: skipping it is better than stalling every other scope.
            logger.error("Skipped scope %s v%s: %s", item.get("scope_key"), item.get("version"), exc)
            return False

    # -- the panel ----------------------------------------------------------------

    def fetch(self, *, since: int, after: str = "", full: bool = False) -> dict[str, Any]:
        params: dict[str, Any] = {"since": since, "limit": PAGE_SIZE}
        if after:
            params["after"] = after
        if full:
            params["full"] = 1
        try:
            response = self.http.get(
                f"{self.panel_url}{SETTINGS_PATH}", params=params, headers={AGENT_KEY_HEADER: self.agent_key}
            )
        except httpx.HTTPError as exc:
            raise PullUnavailable(f"{type(exc).__name__}: {exc}") from exc
        if response.status_code == 200:
            return response.json()
        if response.status_code == 403:
            reason = ""
            try:
                reason = (response.json() or {}).get("reason") or ""
            except ValueError:
                pass
            if reason == "pull_disabled":
                raise PullDisabled("The panel has not switched this server to pull its settings.")
            raise PullRefused(f"The panel refused this agent ({response.status_code}).")
        if response.status_code == 401:
            raise PullRefused("The panel refused this agent's key (401).")
        retry_after = None
        if response.status_code == 429:
            try:
                retry_after = float(response.headers.get("Retry-After") or 0) or None
            except ValueError:
                retry_after = None
        raise PullUnavailable(f"The panel answered {response.status_code}.", retry_after)

    # -- passes -------------------------------------------------------------------

    def pass_from(self, since: int, *, full: bool = False) -> int:
        """Ask from `since` until the panel has nothing more; returns the version reached."""
        after = ""
        for _ in range(MAX_PAGES_PER_PASS):
            page = self.fetch(since=since, after=after, full=full)
            for item in page.get("items") or ():
                if self.apply(item):
                    self.state["written"] += 1
                else:
                    self.state["skipped"] += 1
            nxt = page.get("next") or {}
            since, after = int(nxt.get("since") or since), str(nxt.get("after") or "")
            if not page.get("has_more"):
                return since
        raise PullUnavailable("Too many pages in one pass; trying again later.")

    def step(self) -> None:
        cursor = self.get_cursor()
        reached = self.pass_from(cursor)
        if reached != cursor:
            self.set_cursor(reached)
        else:
            self.state["cursor"] = cursor
        self.state["last_pull_at"] = _now_iso()
        if time.monotonic() - self.last_full_at >= self.full_seconds:
            self.pass_from(0, full=True)
            self.last_full_at = time.monotonic()
            self.state["last_full_at"] = _now_iso()

    def wait_after_failure(self, exc: Exception) -> float:
        self.failures += 1
        if isinstance(exc, PullDisabled):
            return self.disabled_seconds
        if isinstance(exc, PullRefused):
            return REFUSED_KEY_RETRY_SECONDS
        if isinstance(exc, PullUnavailable) and exc.retry_after:
            return min(exc.retry_after, MAX_BACKOFF_SECONDS)
        ceiling = min(MAX_BACKOFF_SECONDS, 2 ** min(self.failures, 9))
        return random.uniform(ceiling / 2, ceiling)

    def run(self) -> None:
        logger.info("Settings pull from %s every %.0f s (full every %.0f s)",
                    self.panel_url, self.poll_seconds, self.full_seconds)
        while not self.stopping:
            try:
                self.step()
                self.failures = 0
                self.state["last_error"] = None
                self._sleep(self.poll_seconds)
            except Exception as exc:  # never let the thread die; logs keep shipping either way
                delay = self.wait_after_failure(exc)
                self.state["last_error"] = str(exc)[:200]
                if self.cache.redis is not None and not isinstance(exc, (PullDisabled, PullRefused, PullUnavailable)):
                    # Unknown trouble may be a broken connection: start the next try afresh.
                    try:
                        self._run(self.cache.disconnect())
                    except Exception:
                        pass
                    self.cache.redis = None
                logger.warning("Settings pull: %s Trying again in %.0f s.", exc, delay)
                self._sleep(delay)

    def _sleep(self, seconds: float) -> None:
        deadline = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < deadline:
            time.sleep(min(1.0, max(deadline - time.monotonic(), 0)))

    def stop(self, *_args) -> None:
        self.stopping = True

    def report(self) -> dict[str, Any]:
        return dict(self.state)

    def start_thread(self) -> threading.Thread:
        thread = threading.Thread(target=self.run, name="settings-pull", daemon=True)
        thread.start()
        return thread
