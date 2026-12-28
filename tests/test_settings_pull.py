import dataclasses
import json
import os
import unittest
import uuid

import httpx
import redis

from cloudon_admin_integration.admin_client import AdminPanelClient
from cloudon_admin_integration.agent import Agent, AgentSettings
from cloudon_admin_integration.cache import IntegrationCache
from cloudon_admin_integration.config import IntegrationSettings
from cloudon_admin_integration.settings_pull import (
    AGENT_KEY_HEADER,
    SETTINGS_PATH,
    PullDisabled,
    PullRefused,
    SettingsPuller,
    pull_enabled,
)

TEST_REDIS_PORT = int(os.getenv("TEST_REDIS_PORT") or 16399)


def scope(version, *, company=1001, module="skroutz", domain="vita4you", branch=None, deleted=False, **params):
    """One scope as the panel's feed hands it out (a compatibility push payload)."""
    parameters = params or {"api_key": f"key-{version}"}
    return {
        "company_id": "c-1", "company_code": company, "company_name": "Vita", "module_id": "m-1",
        "module_code": module, "module_name": module.title(), "infrastructure_domain": domain,
        "branch_code": branch, "branch_id": None, "branch_name": None,
        "license_status": "active", "license_state": "ACTIVE", "license_valid_to": "2030-01-01",
        "active": not deleted, "effective_entitlement": "active", "parameters": parameters,
        "version": version, "deleted": deleted, "scope_key": f"{company}:{module}:{branch or '-'}",
        "event_type": "effective_config.pull", "change_reason": "agent_pull",
        # compatibility hints, merged in by the panel
        "operation": "delete" if deleted else "upsert", "params": {"master": parameters, "branches": []},
        "to_date": "2030-01-01", "state": "ACTIVE", "revoked_at": None,
    }


class _Panel:
    """Stands in for GET /api/integration-sync/agent/settings/ over a fixed list of scopes."""

    def __init__(self, items=None, page=2):
        self.items = list(items or [])
        self.page = page
        self.asked = []
        self.answers = []  # (status, body) to give first

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == SETTINGS_PATH
        assert request.headers[AGENT_KEY_HEADER] == "k"
        q = dict(request.url.params)
        self.asked.append(q)
        if self.answers:
            status, body = self.answers.pop(0)
            return httpx.Response(status, json=body)
        since, after = int(q.get("since") or 0), q.get("after") or ""
        rows = sorted(self.items, key=lambda i: (i["version"], i["scope_key"]))
        rows = [r for r in rows if r["version"] > since or (after and r["version"] == since and r["scope_key"] > after)]
        chunk, more = rows[: self.page], len(rows) > self.page
        last = chunk[-1] if chunk else None
        return httpx.Response(200, json={
            "items": chunk, "count": len(chunk), "has_more": more,
            "next": {"since": last["version"] if last else since, "after": last["scope_key"] if (last and more) else ""},
            "latest_version": max([i["version"] for i in self.items] or [0]),
        })


class SettingsPullTests(unittest.TestCase):
    """Against a real Redis (TEST_REDIS_PORT, default 16399); skipped without one."""

    def setUp(self):
        self.redis = redis.Redis(port=TEST_REDIS_PORT, decode_responses=True, socket_connect_timeout=0.2)
        try:
            self.redis.ping()
        except redis.RedisError:
            self.skipTest("no test Redis")
        self.prefix = f"test:{uuid.uuid4().hex}:admin_panel"
        self.cursor_key = f"test:{uuid.uuid4().hex}:cursor"
        self.addCleanup(self._clean)
        self.cfg = dataclasses.replace(
            IntegrationSettings.from_env(), redis_host="localhost", redis_port=TEST_REDIS_PORT, redis_db=0,
            redis_password=None, redis_key_prefix=self.prefix, redis_key_prefix_fallbacks=(),
        )
        self.panel = _Panel()
        self.puller = self._puller()

    def _puller(self, **kw):
        return SettingsPuller(
            panel_url="http://panel", agent_key="k",
            cache=IntegrationCache(self.cfg), admin_client=AdminPanelClient(self.cfg),
            http=httpx.Client(transport=httpx.MockTransport(self.panel)),
            poll_seconds=0, full_seconds=3600, disabled_seconds=300, cursor_key=self.cursor_key, **kw,
        )

    def _clean(self):
        keys = list(self.redis.scan_iter(f"{self.prefix}*")) + [self.cursor_key]
        if keys:
            self.redis.delete(*keys)

    def record(self, module="skroutz", domain="vita4you", company=1001):
        raw = self.redis.get(f"{self.prefix}:{module}:{domain}:{company}")
        return json.loads(raw) if raw else None

    def test_it_writes_every_scope_and_moves_the_cursor(self):
        self.panel.items = [scope(5, company=1001), scope(5, company=1002), scope(7, company=1003, module="wolt")]
        self.puller.full_seconds = float("inf")

        self.puller.step()

        self.assertEqual(self.record(company=1001)["version"], 5)
        self.assertEqual(self.record(company=1002)["params"]["api_key"], "key-5")
        self.assertEqual(self.record(module="wolt", company=1003)["version"], 7)
        self.assertEqual(self.redis.get(self.cursor_key), "7")
        # Two pages: the first split inside version 5.
        self.assertEqual([q.get("after", "") for q in self.panel.asked], ["", "1002:skroutz:-"])

    def test_next_time_it_asks_from_its_cursor(self):
        self.redis.set(self.cursor_key, 40)
        self.puller.full_seconds = float("inf")
        self.puller.step()
        self.assertEqual(self.panel.asked[0]["since"], "40")

    def test_it_writes_what_the_push_endpoint_writes(self):
        from cloudon_admin_integration.sync_routes import _apply_sync_item

        item = scope(9, branch=None)
        self.puller.apply(item)
        pulled = self.record()

        other = dataclasses.replace(self.cfg, redis_key_prefix=self.prefix + "2")
        cache = IntegrationCache(other)
        loop = self.puller.loop
        loop.run_until_complete(cache.connect())
        loop.run_until_complete(_apply_sync_item(item, cache=cache, admin_client=AdminPanelClient(other)))
        pushed = json.loads(self.redis.get(f"{self.prefix}2:skroutz:vita4you:1001"))
        self.redis.delete(*self.redis.scan_iter(f"{self.prefix}2*"))

        volatile = {"updated_at", "stale_at", "cached_at", "synced_at"}
        self.assertEqual({k: v for k, v in pulled.items() if k not in volatile},
                         {k: v for k, v in pushed.items() if k not in volatile})

    def test_a_deleted_scope_is_removed(self):
        self.puller.apply(scope(3))
        self.assertIsNotNone(self.record())
        self.puller.apply(scope(4, deleted=True))
        self.assertIsNone(self.record())

    def test_an_older_version_does_not_roll_a_scope_back(self):
        self.puller.apply(scope(10, api_key="new"))
        self.puller.apply(scope(8, api_key="old"))
        self.assertEqual(self.record()["params"]["api_key"], "new")

    def test_a_malformed_scope_is_skipped_and_the_rest_written(self):
        self.panel.items = [scope(2, company=1001), {"version": 2, "scope_key": "zz", "bad": True},
                            scope(3, company=1002)]
        self.puller.full_seconds = float("inf")
        self.puller.step()
        self.assertIsNotNone(self.record(company=1001))
        self.assertIsNotNone(self.record(company=1002))
        self.assertEqual(self.redis.get(self.cursor_key), "3")

    def test_pull_not_enabled_on_the_panel_waits_and_keeps_the_cursor(self):
        self.redis.set(self.cursor_key, 12)
        self.panel.answers = [(403, {"detail": "no", "reason": "pull_disabled"})]
        with self.assertRaises(PullDisabled) as ctx:
            self.puller.step()
        self.assertEqual(self.puller.wait_after_failure(ctx.exception), 300)
        self.assertEqual(self.redis.get(self.cursor_key), "12")

    def test_a_refused_key_waits_a_minute(self):
        self.panel.answers = [(401, {"detail": "no"})]
        with self.assertRaises(PullRefused) as ctx:
            self.puller.step()
        self.assertEqual(self.puller.wait_after_failure(ctx.exception), 60)

    def test_the_full_pass_reads_everything_and_moves_no_cursor(self):
        self.panel.items = [scope(5), scope(6, company=1002)]
        self.redis.set(self.cursor_key, 6)
        self.puller.full_seconds = 0  # due now

        self.puller.step()

        full = [q for q in self.panel.asked if q.get("full") == "1"]
        self.assertEqual(full[0]["since"], "0")
        self.assertEqual(self.redis.get(self.cursor_key), "6")
        self.assertIsNotNone(self.record(company=1002))

    def test_it_touches_nothing_outside_the_panels_namespace(self):
        neighbour = f"test:{uuid.uuid4().hex}:fetch:order:1"
        self.redis.set(neighbour, "keep")
        self.addCleanup(self.redis.delete, neighbour)
        self.panel.items = [scope(1)]
        self.puller.full_seconds = 0
        self.puller.step()
        self.assertEqual(self.redis.get(neighbour), "keep")

    def test_the_agent_reports_the_pull(self):
        cfg = AgentSettings(
            panel_url="http://panel", agent_key="k", redis_host="localhost", redis_port=TEST_REDIS_PORT,
            redis_db=0, redis_password=None, stream=f"test:logs:{uuid.uuid4().hex}", dead_stream="x:dead",
            consumer="t", block_ms=10, reclaim_seconds=60, heartbeat_seconds=60, http_timeout_seconds=5,
        )
        agent = Agent(cfg, http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, json={}))))
        agent.settings_pull = self.puller
        self.assertIn("settings_pull", agent.report())
        self.assertNotIn("settings_pull", Agent(cfg).report())


class EnabledFlagTests(unittest.TestCase):
    def test_off_unless_asked(self):
        old = os.environ.pop("AGENT_CONFIG_PULL", None)
        try:
            self.assertFalse(pull_enabled())
            os.environ["AGENT_CONFIG_PULL"] = "1"
            self.assertTrue(pull_enabled())
        finally:
            os.environ.pop("AGENT_CONFIG_PULL", None)
            if old is not None:
                os.environ["AGENT_CONFIG_PULL"] = old
