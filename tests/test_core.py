"""核心逻辑单测：全部用假快照/假 provider，不触碰真实账号。"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from io import StringIO
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.models import QuotaSnapshot, Window, Event
from core.store import Store
from core.bus import Bus
from core import analysis
from core.pipeline import Pipeline, _verdict
from providers.base import Provider, Account, FREE_READ, PING

CONF = {"analysis": {"thresholds": [80, 95], "alert_dedup_minutes": 30,
                     "rollover_tol_short_s": 180, "rollover_tol_long_s": 900}}
NOW = 1_800_000_000


def snap(acct="a", used=10, reset=NOW + 3600, wid="5h", span=18000, credits=None):
    return QuotaSnapshot("fake", acct, windows=[Window(wid, wid, used, reset, span)],
                         credits=credits, fetched_at=NOW)


class FakeProvider(Provider):
    capabilities = {FREE_READ, PING}
    anchor_tolerance_s = 0

    def __init__(self, pre, post, ping_ok=True):
        super().__init__({})
        self.name = "fake"
        self.pre, self.post, self.ping_ok = pre, post, ping_ok
        self.reads = 0

    def accounts(self):
        return [Account("a", "a", {})]

    def read(self, account):
        self.reads += 1
        return self.pre if self.reads == 1 else self.post

    def ping(self, account, budget_start):
        from core.models import PingResult
        return PingResult("fake", "a", self.ping_ok, "a OK 1s | hi", duration_s=1)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.dir.name, "t.db"))
        self.events = []
        # 同步总线桩：断言不受异步派发竞态影响
        self.bus = type("SyncBus", (), {"publish": lambda _self, ev: self.events.append(ev)})()

    def tearDown(self):
        self.dir.cleanup()

    def ingest(self, s, count_rollover=True):
        pipe = Pipeline([], self.store, self.bus, CONF)
        pipe._ingest(SimpleNamespace(name=s.provider), Account(s.account, s.account, {}), s,
                     count_rollover)


class TestRollover(Base):
    def test_real_rollover_counted(self):
        self.ingest(snap(used=30, reset=NOW + 3600))
        self.ingest(snap(used=0, reset=NOW + 3600 + 18000))
        rolls = self.store.kv_get("rolls")
        self.assertEqual(rolls["fake/a"]["5h"]["n"], 1)

    def test_idle_drift_not_counted(self):
        self.ingest(snap(used=0, reset=NOW + 3600))
        self.ingest(snap(used=0, reset=NOW + 3600 + 18000))
        self.assertEqual(self.store.kv_get("rolls", {}), {})

    def test_jitter_not_counted(self):
        self.ingest(snap(used=30, reset=NOW + 3600))
        self.ingest(snap(used=31, reset=NOW + 3602))
        self.assertEqual(self.store.kv_get("rolls", {}), {})

    def test_weekly_tolerance(self):
        self.ingest(snap(used=30, reset=NOW + 3600, wid="7d", span=604800))
        self.ingest(snap(used=31, reset=NOW + 3600 + 600, wid="7d", span=604800))
        self.assertEqual(self.store.kv_get("rolls", {}), {})
        self.ingest(snap(used=0, reset=NOW + 3600 + 604800, wid="7d", span=604800))
        self.assertEqual(self.store.kv_get("rolls")["fake/a"]["7d"]["n"], 1)


class TestThreshold(Base):
    def test_alert_and_dedup(self):
        self.ingest(snap(used=96))
        alerts = [e for e in self.events if e.type == "alert"]
        self.assertEqual(len(alerts), 1)
        self.events.clear()
        self.ingest(snap(used=97))
        self.assertEqual([e for e in self.events if e.type == "alert"], [])

    def test_clears_below_threshold(self):
        self.ingest(snap(used=96))
        self.ingest(snap(used=5))
        self.assertEqual(self.store.kv_get("thresh", {}), {})
        self.events.clear()
        self.ingest(snap(used=96))
        self.assertEqual(len([e for e in self.events if e.type == "alert"]), 1)

    def test_long_window_alert_once_per_cycle(self):
        self.ingest(snap(used=96, wid="30d", span=2592000))
        self.assertEqual(len([e for e in self.events if e.type == "alert"]), 1)
        thresh = self.store.kv_get("thresh")
        for rec in thresh.values():
            rec["ts"] -= 3600          # 模拟超过 dedup 间隔
        self.store.kv_set("thresh", thresh)
        self.events.clear()
        self.ingest(snap(used=97, wid="30d", span=2592000))
        self.assertEqual([e for e in self.events if e.type == "alert"], [])
        self.events.clear()
        self.ingest(snap(used=97, reset=NOW + 3600 + 2592000, wid="30d", span=2592000))
        self.assertEqual(len([e for e in self.events if e.type == "alert"]), 1)  # 新周期再报

    def test_short_window_repeats_after_dedup(self):
        self.ingest(snap(used=96))
        thresh = self.store.kv_get("thresh")
        for rec in thresh.values():
            rec["ts"] -= 3600
        self.store.kv_set("thresh", thresh)
        self.events.clear()
        self.ingest(snap(used=97))
        self.assertEqual(len([e for e in self.events if e.type == "alert"]), 1)


class TestCredits(Base):
    def test_new_and_expiring(self):
        c1 = {"kind": "cards", "available": 1,
              "cards": [{"id": "x", "expires_at": NOW + 86400 * 10}]}
        self.ingest(snap(credits=c1))          # 首次建基线不报
        c2 = {"kind": "cards", "available": 2,
              "cards": [{"id": "x", "expires_at": NOW + 86400 * 10},
                        {"id": "y", "expires_at": NOW + 86400 * 2}]}
        self.ingest(snap(credits=c2))
        ev = self.store.kv_get("credit_events")
        kinds = sorted(e["kind"] for e in ev)
        self.assertEqual(kinds, ["expiring", "new"])
        summary = analysis.drain_summary(self.store, [("fake", "a")])
        self.assertIn("🎁", summary)
        self.assertIn("⏰", summary)
        self.assertEqual(self.store.kv_get("credit_events"), [])

    def test_missing_and_partial_card_details_keep_the_baseline(self):
        cards = [{"id": "a"}, {"id": "b"}]
        for details in (cards, None, cards[:1], cards):
            self.ingest(snap(credits={"kind": "cards", "available": 2, "cards": details}))
        self.assertEqual(self.store.kv_get("credit_events", []), [])


class TestCodexNormalize(unittest.TestCase):
    def test_uses_server_window_duration_and_all_buckets(self):
        from providers.codex import _normalize

        payload = {
            "rateLimits": {"limitId": "codex", "planType": "plus",
                           "primary": {"windowDurationMins": 300, "usedPercent": 2}},
            "rateLimitsByLimitId": {
                "codex": {"primary": {"windowDurationMins": 15, "usedPercent": 25,
                                     "resetsAt": NOW}, "secondary": None},
                "other": {"limitName": "Other", "primary": {"windowDurationMins": 60}},
            },
        }
        result = _normalize(payload, "a")
        self.assertEqual(result.plan, "plus")
        self.assertEqual([(w.id, w.label, w.span_seconds) for w in result.windows],
                         [("15m", "15分钟", 900), ("other:1h", "Other · 1小时", 3600)])
        self.assertEqual((result.windows[0].used_percent, result.windows[0].resets_at), (25, NOW))

    def test_preserves_legacy_window_ids_and_unknown_card_states(self):
        from providers.codex import _normalize

        limits = {"primary": {"windowDurationMins": 300}, "secondary": {"windowDurationMins": 10080}}
        for upstream, expected in [(None, (None, None)),
                                   ({"availableCount": 2, "credits": None}, (2, None)),
                                   ({"availableCount": 0, "credits": []}, (0, []))]:
            with self.subTest(upstream=upstream):
                result = _normalize({"rateLimits": limits, "rateLimitResetCredits": upstream}, "a")
                self.assertEqual([w.id for w in result.windows], ["5h", "7d"])
                self.assertEqual((result.credits["available"], result.credits["cards"]), expected)


class TestCodexRpc(unittest.TestCase):
    def run_fake_server(self, script, timeout):
        from providers.codex import rpc

        popen = subprocess.Popen
        processes = []

        def launch(*args, **kwargs):
            self.assertEqual(kwargs["creationflags"], getattr(subprocess, "CREATE_NO_WINDOW", 0))
            proc = popen([sys.executable, "-u", "-c", script], **kwargs)
            processes.append(proc)
            return proc

        with patch.object(rpc.subprocess, "Popen", side_effect=launch):
            result = rpc.read_limits("fake-codex", "unused", timeout)
        self.assertIsNotNone(processes[0].returncode)
        self.assertTrue(processes[0].stdin.closed)
        self.assertTrue(processes[0].stdout.closed)
        return result

    def test_silent_server_is_killed_at_deadline(self):
        start = time.monotonic()
        result, error = self.run_fake_server("import time; time.sleep(3)", timeout=0.25)
        self.assertIsNone(result)
        self.assertIn("initialize 超时", error)
        self.assertLess(time.monotonic() - start, 2)

    def test_reads_reply_after_interleaved_notifications(self):
        script = '''
import sys

sys.stdin.readline()
print('{"id":1,"result":{}}')
sys.stdin.readline()
sys.stdin.readline()
print('{"method":"account/rateLimits/updated","params":{}}')
print('{"id":2,"result":{"rateLimits":{"limitId":"codex"}}}')
'''
        result, error = self.run_fake_server(script, timeout=2)
        self.assertIsNone(error)
        self.assertEqual(result, {"rateLimits": {"limitId": "codex"}})

    def test_rate_limits_timeout_and_initialization_error_report_the_stage(self):
        script = '''
import json
import sys
import time

request = json.loads(sys.stdin.readline())
print(json.dumps({"id": request["id"], "result": {}}))
assert json.loads(sys.stdin.readline()) == {"method": "initialized"}
request = json.loads(sys.stdin.readline())
assert request == {"id": 2, "method": "account/rateLimits/read"}
time.sleep(3)
'''
        result, error = self.run_fake_server(script, timeout=1)
        self.assertIsNone(result)
        self.assertIn("account/rateLimits/read 超时", error)

        script = '''import sys
sys.stdin.readline()
print('{"id":1,"error":{"code":-32600,"message":"bad initialize"}}')
'''
        result, error = self.run_fake_server(script, timeout=2)
        self.assertIsNone(result)
        self.assertIn("initialize RPC 错误", error)


class TestAntigravityReader(unittest.TestCase):
    def test_quota_commands_run_without_console(self):
        from providers.antigravity import reader

        response = subprocess.CompletedProcess([], 0, '{"status":"SUCCESS"}', "")
        with patch.object(subprocess, "run", return_value=response) as run:
            data, error = reader.run_slash_json(["wsl.exe", "--", "agy"], "/usage")
        self.assertEqual(data, {"status": "SUCCESS"})
        self.assertIsNone(error)
        self.assertEqual(run.call_args.kwargs["creationflags"],
                         getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.assertIsNone(run.call_args.kwargs["env"])

    def test_windows_quota_reads_disable_the_cli_updater(self):
        from providers.antigravity import reader

        response = subprocess.CompletedProcess([], 0, '{"status":"SUCCESS"}', "")
        with patch("os.name", "nt"), patch.dict(os.environ, {"AGY_CLI_DISABLE_AUTO_UPDATE": "1"}):
            with patch.object(subprocess, "run", return_value=response) as run:
                reader.run_slash_json([r"C:\bin\agy.exe"], "/usage")
            self.assertEqual(run.call_args.kwargs["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"], "true")
            self.assertEqual(os.environ["AGY_CLI_DISABLE_AUTO_UPDATE"], "1")


class TestBurn(Base):
    def test_rate(self):
        s = snap(used=10, reset=NOW + 14400)
        s.fetched_at = NOW - 3600
        self.ingest(s)
        s2 = snap(used=30, reset=NOW + 14400)
        s2.fetched_at = NOW
        self.ingest(s2)
        b = analysis.burn(self.store, "fake", "a", "5h", now=NOW)
        self.assertAlmostEqual(b["rate_per_h"], 20.0, places=1)

    def test_window_change_invalidates(self):
        s = snap(used=10, reset=NOW + 7200)
        s.fetched_at = NOW - 3600
        self.ingest(s)
        s2 = snap(used=0, reset=NOW + 18000)
        s2.fetched_at = NOW
        self.ingest(s2)
        self.assertIsNone(analysis.burn(self.store, "fake", "a", "5h", now=NOW))


class TestVerdict(unittest.TestCase):
    def setUp(self):
        self.p = FakeProvider(None, None)

    def test_anchored(self):
        pre, post = snap(reset=NOW + 100), snap(reset=NOW + 18000)
        self.assertEqual(_verdict(self.p, Account("a", "a", {}), pre, post), "锚定✔ 新窗口")

    def test_not_expired(self):
        pre = post = snap(reset=NOW + 10000)
        self.assertEqual(_verdict(self.p, Account("a", "a", {}), pre, post), "窗口未过期(无需锚定)")

    def test_inactive(self):
        post = snap(reset=None)
        self.assertEqual(_verdict(self.p, Account("a", "a", {}), snap(), post), "窗口未激活")

    def test_unknown_pre(self):
        pre = QuotaSnapshot("fake", "a", ok=False, error="x")
        self.assertEqual(_verdict(self.p, Account("a", "a", {}), pre, snap()), "状态未知")


class TestPipeline(Base):
    def test_ping_no_double_rollover_count(self):
        pre = snap(used=30, reset=NOW + 100)
        post = snap(used=1, reset=NOW + 18000)
        p = FakeProvider(pre, post)
        pipe = Pipeline([p], self.store, self.bus, CONF)
        res = pipe.ping_grid()
        self.assertEqual(res[0].verdict, "锚定✔ 新窗口")
        self.assertEqual(self.store.kv_get("rolls", {}), {})   # ping 自身锚定不计轮转
        pipe.sample()                                          # 下一轮采样也不重复计
        self.assertEqual(self.store.kv_get("rolls", {}), {})

    def test_summary_drains(self):
        self.ingest(snap(used=30, reset=NOW + 3600))
        self.ingest(snap(used=0, reset=NOW + 21600))
        p = FakeProvider(snap(), snap())
        pipe = Pipeline([p], self.store, self.bus, CONF)
        pipe.ping_grid()
        summaries = [e for e in self.events if e.type == "daily_summary"]
        self.assertEqual(len(summaries), 1)
        self.assertIn("5h×1", summaries[0].text)

    def test_ingest_rolls_back_snapshot_and_analysis_together(self):
        self.ingest(snap(used=25, reset=NOW + 3600))
        with patch.object(analysis, "_credit_events", side_effect=RuntimeError("analysis failed")):
            with self.assertRaises(RuntimeError):
                self.ingest(snap(used=95, reset=NOW + 21600))
        self.assertEqual(self.store.latest()[0]["used_percent"], 25)
        self.assertEqual(self.store.kv_get("rolls"), {})
        self.assertIsNone(self.store.kv_get("thresh"))
        self.assertEqual(self.events, [])

    def test_concurrent_ingest_and_drains_preserve_both_accounts(self):
        self.ingest(snap(acct="a", used=25))
        self.ingest(snap(acct="b", used=25))
        gate = Barrier(2, timeout=2)
        kv_get = Store.kv_get

        def slow_rolls(store, key, default=None):
            value = kv_get(store, key, default)
            if key == "rolls":
                time.sleep(0.05)
            return value

        def ingest(account):
            gate.wait()
            self.ingest(snap(acct=account, used=95, reset=NOW + 21600))

        def drain():
            gate.wait()
            return analysis.drain_summary(self.store, [("fake", "a"), ("fake", "b")])

        with patch.object(Store, "kv_get", slow_rolls), ThreadPoolExecutor(2) as pool:
            list(pool.map(ingest, ["a", "b"]))
            self.assertEqual(set(self.store.kv_get("rolls")), {"fake/a", "fake/b"})
            self.assertEqual(len(self.store.kv_get("thresh")), 2)
            results = [pool.submit(drain) for _ in range(2)]
            summaries = [summary for f in results if (summary := f.result())]
        self.assertEqual(len(summaries), 1)
        self.assertIn("a 5h×1", summaries[0])
        self.assertIn("b 5h×1", summaries[0])

    def test_ping_exception_is_recorded_as_failure(self):
        p = FakeProvider(snap(), snap())
        pipe = Pipeline([p], self.store, self.bus, CONF)
        with patch.object(p, "ping", side_effect=RuntimeError("ping failed")):
            results = pipe.ping_grid()
        self.assertEqual(len(results), 1)
        self.assertFalse(results[0].ok)
        self.assertEqual(self.store.last_ping("fake", "a")["ok"], 0)


class TestManualPing(Base):
    def run_ping(self, p, force=False):
        from cli import cmd_ping

        app = SimpleNamespace(providers=[p], pipeline=Pipeline([p], self.store, self.bus, CONF))
        with redirect_stdout(StringIO()):
            return cmd_ping(app, SimpleNamespace(account=None, force=force))

    def test_failed_preflight_blocks_ping_even_with_force(self):
        for force in (False, True):
            p = FakeProvider(QuotaSnapshot("fake", "a", ok=False, error="offline"), snap())
            with patch.object(p, "ping") as ping:
                self.assertNotEqual(self.run_ping(p, force=force), 0)
                ping.assert_not_called()

    def test_force_allows_known_expired_window_and_reuses_preflight(self):
        pre = snap(reset=int(time.time()) - 1)
        p = FakeProvider(pre, snap())
        with patch.object(p, "ping") as ping:
            self.assertEqual(self.run_ping(p), 2)
            ping.assert_not_called()
        p = FakeProvider(pre, snap())
        self.assertEqual(self.run_ping(p, force=True), 0)
        self.assertEqual(p.reads, 2)  # CLI 预检一次，ping 后一次


class TestStoreConnections(Base):
    def test_worker_connections_close_after_each_operation(self):
        connect = sqlite3.connect
        connections = []

        class TrackedConnection(sqlite3.Connection):
            closed = False

            def close(self):
                super().close()
                self.closed = True

        def track(*args, **kwargs):
            con = connect(*args, factory=TrackedConnection, **kwargs)
            connections.append(con)
            return con

        with patch("core.store.sqlite3.connect", side_effect=track), ThreadPoolExecutor(2) as pool:
            list(pool.map(self.store.latest, [None] * 6))
            self.ingest(snap())
        self.assertEqual(len(connections), 7)
        self.assertTrue(all(con.closed for con in connections))


class TestEventFlags(Base):
    def test_key_pin_dismiss_and_prune(self):
        e1, e2 = Event("info", "x"), Event("warn", "y")
        self.store.add_event(e1)
        self.store.add_event(e2)
        self.assertTrue(e1.key and e2.key and e1.key != e2.key)
        self.store.pin_event(e2.key, True)
        rows = self.store.recent_events(10)
        self.assertEqual([r["text"] for r in rows], ["y", "x"])   # 置顶优先
        self.assertEqual(rows[0]["pinned"], 1)
        self.store.dismiss_event(e2.key)
        self.assertEqual([r["text"] for r in self.store.recent_events(10)], ["x"])
        self.store.pin_event(e1.key, True)
        self.store.prune(0)   # 置顶事件不被保留期清理
        self.assertEqual([r["text"] for r in self.store.recent_events(10)], ["x"])


class TestCardPush(Base):
    def test_render_archive_and_event(self):
        p = FakeProvider(snap(), snap())
        conf = {**CONF, "data_dir": self.dir.name}
        pipe = Pipeline([p], self.store, self.bus, conf)
        self.ingest(snap(used=30))
        path = pipe.push_card()
        self.assertTrue(path and os.path.exists(path))
        evs = [e for e in self.events if e.type == "card"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].data["path"], path)
        n0 = len(self.events)
        self.assertTrue(pipe.push_card(publish=False))
        self.assertEqual(len([e for e in self.events if e.type == "card"]), 1)
        self.assertEqual(len(self.events), n0)

    def test_missing_pillow_reports_render_error(self):
        pipe = Pipeline([], self.store, self.bus, CONF)
        with patch.dict(sys.modules, {"core.card": None}), self.assertLogs("core.pipeline", "WARNING"):
            self.assertIsNone(pipe.push_card())
        self.assertIn("额度卡片渲染失败", self.events[0].text)


class TestFeishuCard(unittest.TestCase):
    def test_match_and_route(self):
        from notifiers.feishu import FeishuNotifier
        n = FeishuNotifier({"notify_types": ["card"], "chat_id": "x"}, ".")
        ev = Event("card", "x", data={"path": "p.png"})
        self.assertTrue(n.match(ev))
        self.assertFalse(n.match(Event("daily_summary", "x")))
        calls = []
        n.send_image = lambda p: calls.append(p) or True
        n.handle(ev)
        self.assertEqual(calls, ["p.png"])

    def test_failed_delivery_logs_status_without_payload_or_token(self):
        from urllib.error import HTTPError
        from notifiers.feishu import FeishuNotifier

        n = FeishuNotifier({"chat_id": "test"}, ".")
        n._token, n._token_exp = "test-token", time.time() + 3600
        error = HTTPError("https://example.test", 429, "Too Many Requests", None, None)
        with patch("notifiers.feishu.urllib.request.urlopen", side_effect=error):
            with self.assertLogs("notifiers.feishu", "WARNING") as logs:
                n.handle(Event("alert", "test-payload"))
        self.assertIn("HTTP 429", logs.output[0])
        self.assertNotIn("test-token", logs.output[0])
        self.assertNotIn("test-payload", logs.output[0])


class TestQoderCNNormalize(unittest.TestCase):
    """纯归一化单测：假 payload，不触网。"""
    USAGE = {"userId": "u", "userType": "personal_professional",
             "expiresAt": 1796918400000,
             "userQuota": {"total": 2000, "used": 2000, "remaining": 0, "percentage": 1.0,
                           "unit": "credits"},
             "addOnQuota": {"total": 2700, "used": 2123, "remaining": 577, "percentage": 0.79,
                            "unit": "credits"}}
    STATUS = {"userTag": "Pro", "nextResetAt": 1796918400000}

    def test_buckets_and_percent_scale(self):
        from providers.qodercn import normalize
        s = normalize(self.USAGE, self.STATUS, "a@x")
        self.assertEqual([w.id for w in s.windows], ["plan", "addon"])
        self.assertEqual(s.window("plan").used_percent, 100.0)
        self.assertEqual(s.window("addon").used_percent, 79.0)
        self.assertEqual(s.window("plan").resets_at, 1796918400)
        self.assertIsNone(s.window("addon").resets_at)
        self.assertEqual(s.plan, "Pro")
        self.assertEqual((s.window("addon").remaining, s.window("addon").total,
                          s.window("addon").unit), (577, 2700, "credits"))

    def test_org_bucket_and_label(self):
        from providers.qodercn import normalize
        usage = dict(self.USAGE, orgResourcePackage={"cap": 5000, "used": 2207,
                                                    "remaining": 2793, "percentage": 0.44})
        s = normalize(usage, {"userTag": "Teams", "orgName": "某大学"}, "b@x")
        self.assertEqual([w.id for w in s.windows], ["plan", "addon", "org"])
        self.assertEqual(s.window("org").used_percent, 44.0)
        self.assertEqual(s.plan, "Teams · 某大学")
        self.assertEqual((s.window("org").remaining, s.window("org").total), (2793, 5000))

    def test_never_expire_sentinel_filtered(self):
        from providers.qodercn import normalize
        usage = dict(self.USAGE, expiresAt=253402214400000)
        s = normalize(usage, None, "a@x")
        self.assertIsNone(s.window("plan").resets_at)

    def test_status_reset_preferred(self):
        from providers.qodercn import normalize
        s = normalize(self.USAGE, {"nextResetAt": 1796918400000 + 3600000}, "a@x")
        self.assertEqual(s.window("plan").resets_at, 1796918400 + 3600)


class TestCheckinParse(unittest.TestCase):
    """纯解析活动面，不触网。"""
    def _feed(self, status):
        return {"campaigns": [{"actionType": "CLAIM_BENEFIT", "claimStatus": status,
                               "campaignId": "cid", "endAt": 1796918400,
                               "benefit": {"amount": 100,
                                           "validity": {"mode": "RELATIVE_DAYS", "days": 30}}}]}

    def test_claimable(self):
        from providers.qodercn import parse_checkin
        d = parse_checkin(self._feed("CLAIMABLE"))
        self.assertEqual(d["status"], "claimable")
        self.assertEqual((d["amount"], d["validity_days"], d["next_refresh"], d["campaign_id"]),
                         (100, 30, 1796918400, "cid"))

    def test_claimed_is_already(self):
        from providers.qodercn import parse_checkin
        self.assertEqual(parse_checkin(self._feed("CLAIMED"))["status"], "already")

    def test_view_details_ignored(self):
        from providers.qodercn import parse_checkin
        feed = {"campaigns": [{"actionType": "VIEW_DETAILS", "claimStatus": "CLAIMED"}]}
        self.assertEqual(parse_checkin(feed)["status"], "unavailable")

    def test_nested_data_shape(self):
        from providers.qodercn import parse_checkin
        feed = {"data": {"campaigns": self._feed("CLAIMABLE")["campaigns"]}}
        self.assertEqual(parse_checkin(feed)["status"], "claimable")

    def test_absolute_validity_no_days(self):
        from providers.qodercn import parse_checkin
        feed = self._feed("CLAIMABLE")
        feed["campaigns"][0]["benefit"]["validity"] = {"mode": "ABSOLUTE"}
        self.assertIsNone(parse_checkin(feed)["validity_days"])


class TestCheckinPipeline(Base):
    def _provider(self, result):
        from providers.base import Provider, Account, FREE_READ, CHECKIN

        class P(Provider):
            capabilities = {FREE_READ, CHECKIN}

            def __init__(self):
                super().__init__({})
                self.name = "fake"
                self.calls = 0

            def accounts(self):
                return [Account("a", "a", {"checkin": True}), Account("b", "b", {})]

            def checkin(self, account):
                self.calls += 1
                return dict(result)
        return P()

    def test_claim_event_and_window_dedup(self):
        p = self._provider({"status": "claimed", "amount": 100, "validity_days": 30,
                            "next_refresh": time.time() + 3600})
        pipe = Pipeline([p], self.store, self.bus, CONF)
        pipe.checkin()
        self.assertEqual(p.calls, 1)                       # b 未开启 checkin
        evs = [e for e in self.events if e.type == "checkin"]
        self.assertEqual(len(evs), 1)
        self.assertIn("+100", evs[0].text)
        pipe.checkin()                                     # 本窗已领且未翻页 → 跳过
        self.assertEqual(p.calls, 1)
        self.assertEqual(len([e for e in self.events if e.type == "checkin"]), 1)

    def test_window_flip_retries(self):
        p = self._provider({"status": "already", "next_refresh": time.time() - 10})
        pipe = Pipeline([p], self.store, self.bus, CONF)
        pipe.checkin()
        pipe.checkin()                                     # next_refresh 已过 → 重试
        self.assertEqual(p.calls, 2)

    def test_error_reported_once(self):
        p = self._provider({"status": "error", "message": "boom"})
        pipe = Pipeline([p], self.store, self.bus, CONF)
        pipe.checkin()
        pipe.checkin()                                     # 同一错误只报一次
        self.assertEqual(p.calls, 2)
        self.assertEqual(len([e for e in self.events if e.type == "checkin"]), 1)

    def test_concurrent_checkin_lease_blocks_duplicate_across_pipelines(self):
        import threading
        from providers.base import Provider, Account, FREE_READ, CHECKIN

        entered = threading.Event()
        release = threading.Event()
        calls = []

        class SlowCheckinProvider(Provider):
            capabilities = {FREE_READ, CHECKIN}

            def __init__(self):
                super().__init__({})
                self.name = "fake"

            def accounts(self):
                return [Account("a", "a", {"checkin": True})]

            def checkin(self, account):
                calls.append(account.id)
                entered.set()
                release.wait(timeout=2)
                return {"status": "claimed", "amount": 100, "validity_days": 30,
                        "next_refresh": time.time() + 3600}

        p = SlowCheckinProvider()
        # 两个独立 Pipeline 共享同一 Store，模拟常驻服务与手动 CLI 跨进程并发
        pipe1 = Pipeline([p], self.store, self.bus, CONF)
        pipe2 = Pipeline([p], self.store, self.bus, CONF)
        t = threading.Thread(target=pipe1.checkin)
        t.start()
        self.assertTrue(entered.wait(timeout=2))
        pipe2.checkin()                                    # 租约生效 → 直接跳过
        release.set()
        t.join(timeout=2)
        self.assertEqual(calls, ["a"])
        self.assertEqual(self.store.kv_get("checkin")["fake/a"]["status"], "claimed")
        self.assertEqual(self.store.kv_get("checkin_inflight", {}), {})

    def test_expired_lease_recovers_and_already_keeps_claimed(self):
        self.store.kv_set("checkin_inflight", {"fake/a": {"token": "stale", "until": time.time() - 5}})
        p = self._provider({"status": "claimed", "amount": 100, "next_refresh": time.time() + 3600})
        pipe = Pipeline([p], self.store, self.bus, CONF)
        pipe.checkin()
        self.assertEqual(p.calls, 1)
        self.assertEqual(self.store.kv_get("checkin")["fake/a"]["status"], "claimed")

        # 模拟极端情况下后到的 already 结果不覆盖同窗已记录的 claimed
        p2 = self._provider({"status": "already", "amount": 100, "next_refresh": time.time() + 3600})
        self.store.kv_set("checkin", {"fake/a": {"status": "claimed", "amount": 100,
                                                 "next_refresh": time.time() + 3600, "ts": time.time()}})
        with patch.object(self.store, "kv_get", side_effect=[
            {}, {}, {}, self.store.kv_get("checkin"),
        ]):
            Pipeline([p2], self.store, self.bus, CONF)._checkin_one(p2, Account("a", "a", {"checkin": True}))
        self.assertEqual(self.store.kv_get("checkin")["fake/a"]["status"], "claimed")


class TestBusShutdown(unittest.TestCase):
    def test_shutdown_drains_pending_events(self):
        bus = Bus()
        seen = []

        def slow_handler(ev):
            time.sleep(0.05)
            seen.append(ev.text)

        bus.subscribe(slow_handler)
        bus.publish(Event("info", "e1"))
        bus.publish(Event("info", "e2"))
        bus.shutdown(timeout=5)
        bus.publish(Event("info", "e3"))                   # 关闭后不再接收
        self.assertEqual(seen, ["e1", "e2"])


class TestFailureIsolationAndSummary(Base):
    def test_failed_read_preserves_windows_meta_and_rollover_baseline(self):
        from core.summary import build_summary

        s1 = snap(used=30, reset=NOW + 3600, credits={"kind": "balance", "remaining": 99})
        s1.plan = "Pro"
        s1.fetched_at = NOW
        self.ingest(s1)

        s_fail = QuotaSnapshot("fake", "a", ok=False, error="timeout", fetched_at=NOW + 60)
        self.ingest(s_fail)

        p = FakeProvider(s1, s1)
        summary = build_summary([p], self.store)
        acct = summary["accounts"][0]
        self.assertFalse(acct["ok"])
        self.assertEqual(acct["error"], "timeout")
        self.assertEqual(len(acct["windows"]), 1)
        self.assertEqual(acct["plan"], "Pro")
        self.assertEqual(acct["credits"], {"kind": "balance", "remaining": 99})

        s2 = snap(used=0, reset=NOW + 3600 + 18000)
        s2.fetched_at = NOW + 120
        self.ingest(s2)
        self.assertEqual(self.store.kv_get("rolls")["fake/a"]["5h"]["n"], 1)

    def test_non_periodic_bucket_alerts_once_per_stage(self):
        s1 = QuotaSnapshot("qodercn", "a", windows=[Window("addon", "加购", 85, None, None)], fetched_at=NOW)
        self.ingest(s1)
        self.assertEqual(len([e for e in self.events if e.type == "warn"]), 1)

        thresh = self.store.kv_get("thresh")
        for rec in thresh.values():
            rec["ts"] -= 7200                              # 模拟 2 小时后再次采样
        self.store.kv_set("thresh", thresh)
        self.events.clear()
        self.ingest(s1)
        self.assertEqual([e for e in self.events if e.type in ("warn", "alert")], [])

        # 升级到 96% 应报一次 alert
        s2 = QuotaSnapshot("qodercn", "a", windows=[Window("addon", "加购", 96, None, None)], fetched_at=NOW + 7200)
        self.ingest(s2)
        self.assertEqual(len([e for e in self.events if e.type == "alert"]), 1)

        # 降回阈值以下再越线，应重新告警
        self.events.clear()
        self.ingest(QuotaSnapshot("qodercn", "a", windows=[Window("addon", "加购", 50, None, None)], fetched_at=NOW + 7300))
        self.ingest(QuotaSnapshot("qodercn", "a", windows=[Window("addon", "加购", 85, None, None)], fetched_at=NOW + 7400))
        self.assertEqual(len([e for e in self.events if e.type == "warn"]), 1)

    def test_non_ping_rollover_summary_keeps_details_and_card_refreshes_non_ping(self):
        class ReadOnlyProvider(Provider):
            capabilities = {FREE_READ}

            def __init__(self):
                super().__init__({})
                self.name = "qodercn"
                self.reads = 0

            def accounts(self):
                return [Account("q@x", "q@x", {})]

            def read(self, account):
                self.reads += 1
                return QuotaSnapshot("qodercn", "q@x",
                                     windows=[Window("plan", "套餐月度", 40, NOW + 86400, 2592000)],
                                     fetched_at=NOW + 1000 + self.reads)

        # 模拟非 PING 账号轮转两次
        q0 = QuotaSnapshot("qodercn", "q@x", windows=[Window("plan", "套餐月度", 50, NOW + 3600, 2592000)], fetched_at=NOW)
        q1 = QuotaSnapshot("qodercn", "q@x", windows=[Window("plan", "套餐月度", 10, NOW + 3600 + 2592000, 2592000)], fetched_at=NOW + 10)
        q2 = QuotaSnapshot("qodercn", "q@x", windows=[Window("plan", "套餐月度", 20, NOW + 3600 + 5184000, 2592000)], fetched_at=NOW + 20)
        for s in (q0, q1, q2):
            self.ingest(s)

        ro = ReadOnlyProvider()
        ping_p = FakeProvider(snap(), snap())
        conf = {**CONF, "data_dir": self.dir.name}
        pipe = Pipeline([ping_p, ro], self.store, self.bus, conf)
        pipe.ping_grid_with_card()
        summaries = [e for e in self.events if e.type == "daily_summary"]
        self.assertEqual(len(summaries), 1)
        self.assertIn("q@x 套餐月度×2", summaries[0].text)
        self.assertEqual(ro.reads, 1)


class TestHardening(Base):
    def test_feishu_retries_once_on_expired_token(self):
        import io
        from notifiers.feishu import FeishuNotifier

        n = FeishuNotifier({"chat_id": "c1"}, ".")
        n._token, n._token_exp = "old-tok", time.time() + 3600

        class Resp:
            def __init__(self, body):
                self._body = body

            def read(self):
                return self._body

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        responses = [
            Resp(b'{"code":99991663,"msg":"invalid token"}'),
            Resp(b'{"code":0,"tenant_access_token":"new-tok","expire":7200}'),
            Resp(b'{"code":0,"data":{"message_id":"m1"}}'),
        ]
        with patch("notifiers.feishu._read_env", return_value={"FEISHU_APP_ID": "id", "FEISHU_APP_SECRET": "sec"}), \
             patch("notifiers.feishu.urllib.request.urlopen", side_effect=responses), \
             self.assertLogs("notifiers.feishu", "WARNING"):
            ok = n._post_message("text", {"text": "hi"})
        self.assertTrue(ok)
        self.assertEqual(n._token, "new-tok")

    def test_qodercn_renew_rejects_empty_sot_and_reuses_fresh_session(self):
        from providers.qodercn import QoderCNProvider

        p = QoderCNProvider({})
        old = {"sot": "old", "rt": "rt", "exp": 0, "uid": "u", "machine": ("m1", "m2", "m3")}
        with patch("providers.qodercn.reader.refresh", side_effect=RuntimeError("boom")), \
             patch("providers.qodercn.reader.exchange", return_value={"securityOauthToken": ""}):
            with self.assertRaises(ValueError):
                p._renew("a1", "pat", old, 5)
        self.assertNotIn("a1", p._sessions)

        fresh = {"sot": "fresh", "rt": "rt2", "exp": time.time() + 3600, "uid": "u", "machine": old["machine"]}
        p._sessions["a1"] = fresh
        with patch("providers.qodercn.reader.refresh") as m_ref:
            got = p._renew("a1", "pat", old, 5)
        self.assertEqual(got["sot"], "fresh")
        m_ref.assert_not_called()

    def test_agy_watch_warns_on_docs_error_and_matches_star_footnote(self):
        from providers.antigravity import watch

        docs = ("| Gemini 4 Hydrogen* | Fast |\n"
                "| Gemini 4 Carbon** | Balanced |\n"
                "* Will be removed on 2026-12-10\n"
                "** Will be removed on 2027-01-15\n")
        self.assertIn("2026-12-10", watch._find_retirement(docs, "Gemini 4 Hydrogen"))
        self.assertIn("2027-01-15", watch._find_retirement(docs, "Gemini 4 Carbon"))

        conf = {"ping_model": "gemini-4-hydrogen-low", "accounts": [{"id": "a@x", "cmd": ["agy"]}]}
        with patch.object(watch, "_list_models", return_value=("a@x", ["gemini-4-hydrogen-low"], None)), \
             patch.object(watch, "_fetch_docs", return_value=(None, "URLError: offline")):
            evs = watch.watch_agy(conf)
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0].level, "warn")
        self.assertIn("官方模型文档获取失败", evs[0].text)

    def test_card_clamps_over_100_percent(self):
        from core.card import _rem_pct, _rem_text

        self.assertEqual(_rem_pct({"used_percent": 115}), 0)
        self.assertEqual(_rem_text({"used_percent": 115}), "剩 0%")
        self.assertEqual(_rem_pct({"used_percent": -5}), 100)

    def test_cli_ping_filters_by_provider_prefix(self):
        from cli import cmd_ping

        p1 = FakeProvider(snap(acct="same@x"), snap(acct="same@x"))
        p1.name = "codex"
        p1.accounts = lambda: [Account("same@x", "same@x", {})]
        p2 = FakeProvider(snap(acct="same@x"), snap(acct="same@x"))
        p2.name = "antigravity"
        p2.accounts = lambda: [Account("same@x", "same@x", {})]
        app = SimpleNamespace(providers=[p1, p2], pipeline=Pipeline([p1, p2], self.store, self.bus, CONF))
        with patch.object(p1, "ping", wraps=p1.ping) as m1, \
             patch.object(p2, "ping", wraps=p2.ping) as m2, \
             redirect_stdout(StringIO()):
            rc = cmd_ping(app, SimpleNamespace(account=["codex/same@x"], force=False))
        self.assertEqual(rc, 0)
        self.assertEqual(m1.call_count, 1)
        self.assertEqual(m2.call_count, 0)

    def test_store_enables_wal_and_composite_indexes(self):
        with self.store._conn() as c:
            mode = c.execute("PRAGMA journal_mode").fetchone()[0].lower()
            idxs = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertEqual(mode, "wal")
        self.assertTrue({"idx_snap_pa", "idx_meta_pa", "idx_events_key"}.issubset(idxs))

    def test_summary_includes_prev_same_window_snapshot(self):
        from core.summary import build_summary

        s1 = QuotaSnapshot("fake", "a", windows=[Window("5h", "5h", 12, NOW + 3600, 18000)], fetched_at=NOW - 1200)
        s2 = QuotaSnapshot("fake", "a", windows=[Window("5h", "5h", 25, NOW + 3600, 18000)], fetched_at=NOW)
        self.store.add_snapshot(s1)
        self.store.add_snapshot(s2)
        p = FakeProvider(s1, s2)
        summary = build_summary([p], self.store)
        w = summary["accounts"][0]["windows"][0]
        self.assertEqual(w["prev_ts"], NOW - 1200)
        self.assertEqual(w["prev_used_percent"], 12)

    def test_dismiss_unpinned_events_preserves_pinned(self):
        e1 = Event("info", "keep me")
        e2 = Event("info", "drop me")
        self.store.add_event(e1)
        self.store.add_event(e2)
        self.store.pin_event(e1.key, True)
        cleared = self.store.dismiss_unpinned_events()
        self.assertEqual(cleared, 1)
        rem = self.store.recent_events()
        self.assertEqual([r["key"] for r in rem], [e1.key])


class TestDeepSeekProvider(Base):
    def test_normalize_and_read_with_apk_key(self):
        from providers.deepseek import DeepSeekProvider, normalize

        payload = {
            "is_available": True,
            "balance_infos": [{
                "currency": "CNY",
                "total_balance": "120.28",
                "granted_balance": "0.00",
                "topped_up_balance": "120.28",
            }],
        }
        s = normalize(payload, "DeepSeek", alert_below=20)
        self.assertEqual(s.provider, "deepseek")
        self.assertEqual(s.plan, "API 预付费")
        self.assertEqual(len(s.windows), 1)
        self.assertEqual(s.windows[0].id, "balance-cny")
        self.assertAlmostEqual(s.windows[0].remaining, 120.28)
        self.assertIsNone(s.windows[0].used_percent)
        self.assertIsNone(s.windows[0].total)
        self.assertEqual(s.credits["kind"], "money")
        self.assertAlmostEqual(s.credits["topped_up"], 120.28)

        with tempfile.TemporaryDirectory() as td:
            env_file = os.path.join(td, "deepseek.env")
            with open(env_file, "w", encoding="utf-8") as f:
                f.write("APK_KEY=sk-test-dummy\n")
            p = DeepSeekProvider({"env_file": env_file, "accounts": [{"id": "DeepSeek", "key_env": "APK_KEY", "alert_below": 20}]})
            p.name = "deepseek"
            with patch("providers.deepseek.fetch_balance", return_value=payload) as mock_fetch:
                got = p.read(p.accounts()[0])
        self.assertTrue(got.ok)
        mock_fetch.assert_called_once()
        self.assertAlmostEqual(got.windows[0].remaining, 120.28)

    def test_low_balance_alert_dedup_and_reset_after_topup(self):
        def bsnap(rem, ts):
            return QuotaSnapshot(
                "deepseek", "DeepSeek",
                windows=[Window("balance-cny", "账户余额", None, None, None, remaining=rem, unit="CNY",
                                extra={"alert_below": 20})],
                credits={"kind": "money", "currency": "CNY", "total": rem, "topped_up": rem, "granted": 0.0},
                plan="API 预付费", fetched_at=ts,
            )

        self.ingest(bsnap(25.0, NOW - 300))
        self.assertEqual([e for e in self.events if e.level == "alert"], [])

        # 跌破 20 -> 报一次 alert
        self.ingest(bsnap(19.5, NOW - 200))
        alerts = [e for e in self.events if e.level == "alert"]
        self.assertEqual(len(alerts), 1)
        self.assertIn("19.50", alerts[0].text)

        # 持续低于 20 -> 去重不再重复报
        self.ingest(bsnap(15.0, NOW - 100))
        self.assertEqual(len([e for e in self.events if e.level == "alert"]), 1)

        # 充值回到 >=20 后再跌破 -> 重新报警
        self.ingest(bsnap(100.0, NOW - 50))
        self.ingest(bsnap(18.0, NOW))
        self.assertEqual(len([e for e in self.events if e.level == "alert"]), 2)

    def test_summary_history_and_card_render_for_balance(self):
        from core.summary import build_summary
        from core.card import render
        from providers.deepseek import DeepSeekProvider

        p = DeepSeekProvider({"accounts": [{"id": "DeepSeek", "alert_below": 20}]})
        p.name = "deepseek"
        s1 = QuotaSnapshot("deepseek", "DeepSeek",
                           windows=[Window("balance-cny", "账户余额", None, None, None, remaining=125.0, unit="CNY")],
                           credits={"kind": "money", "currency": "CNY", "total": 125.0, "topped_up": 125.0, "granted": 0.0},
                           plan="API 预付费", fetched_at=NOW - 3600)
        s2 = QuotaSnapshot("deepseek", "DeepSeek",
                           windows=[Window("balance-cny", "账户余额", None, None, None, remaining=120.28, unit="CNY")],
                           credits={"kind": "money", "currency": "CNY", "total": 120.28, "topped_up": 120.28, "granted": 0.0},
                           plan="API 预付费", fetched_at=NOW)
        self.store.add_snapshot(s1)
        self.store.add_snapshot(s2)

        summary = build_summary([p], self.store)
        w = summary["accounts"][0]["windows"][0]
        self.assertAlmostEqual(w["remaining"], 120.28)
        self.assertAlmostEqual(w["prev_remaining"], 125.0)
        self.assertEqual(w["alert_below"], 20)

        hist = self.store.history("deepseek", "DeepSeek", "balance-cny", NOW - 7200)
        self.assertEqual([h["remaining"] for h in hist], [125.0, 120.28])

        img = render(summary, now=NOW)
        self.assertEqual(img.size[0], 750)
        self.assertGreater(img.size[1], 200)


class TestDynamicSchedulingAndJitter(Base):
    def test_sample_root_times_respects_bounds_and_min_gap(self):
        import random
        from core.scheduler import sample_root_times

        rng = random.Random(42)
        start_ts, end_ts = 1000.0, 2200.0  # 20 分钟窗口
        for _ in range(30):
            ts = sample_root_times(3, start_ts, end_ts, min_gap_s=180.0, rng=rng)
            self.assertEqual(len(ts), 3)
            self.assertTrue(all(start_ts <= t <= end_ts for t in ts))
            ordered = sorted(ts)
            self.assertGreaterEqual(ordered[1] - ordered[0], 179.9)
            self.assertGreaterEqual(ordered[2] - ordered[1], 179.9)

    def test_avoid_collision_only_pushes_forward(self):
        import random
        from core.scheduler import _avoid_collision

        rng = random.Random(7)
        t = _avoid_collision(1000.0, [990.0, 1050.0], (30.0, 60.0), rng=rng)
        self.assertGreaterEqual(t, 1080.0)

    def test_window_is_active_differs_for_codex_and_antigravity(self):
        from providers.antigravity import AntigravityProvider
        from providers.codex import CodexProvider

        agy = AntigravityProvider({"accounts": []})
        codex = CodexProvider({"accounts": []})
        w_locked_zero = Window("5h", "5小时", 0, NOW + 3600, 18000)      # 已锁定（远早于 now+5h）
        w_drift_zero = Window("5h", "5小时", 0, NOW + 18000 - 6, 18000)  # 空窗漂移（紧贴 now+5h）
        w_used = Window("5h", "5小时", 5, NOW + 18000 - 6, 18000)
        w_exp = Window("5h", "5小时", 5, NOW - 10, 18000)

        self.assertTrue(agy.window_is_active(w_locked_zero, NOW))
        self.assertFalse(agy.window_is_active(w_drift_zero, NOW))
        self.assertTrue(agy.window_is_active(w_used, NOW))
        self.assertFalse(agy.window_is_active(w_exp, NOW))

        self.assertFalse(codex.window_is_active(w_locked_zero, NOW))
        self.assertFalse(codex.window_is_active(w_drift_zero, NOW))
        self.assertTrue(codex.window_is_active(w_used, NOW))
        self.assertFalse(codex.window_is_active(w_exp, NOW))

    def test_pick_ping_prompt_pool(self):
        from providers.base import DEFAULT_PING_PROMPTS, pick_ping_prompt

        self.assertIn(pick_ping_prompt({}), DEFAULT_PING_PROMPTS)
        self.assertIn(pick_ping_prompt({"prompts": ["alpha", "beta"]}), ("alpha", "beta"))
        self.assertEqual(pick_ping_prompt({"prompts": "solo"}), "solo")

    def test_ping_account_skips_active_and_waits_near_expiry(self):
        class MultiFake(FakeProvider):
            def __init__(self, snaps):
                super().__init__(*snaps)
                self.ping_calls = 0

            def ping(self, account, budget_start):
                from core.models import PingResult
                self.ping_calls += 1
                return PingResult(self.name, account.id, True, f"{account.id} OK")

        now_real = time.time()
        # 远未过期（剩余 3000s > 180s）→ 应直接跳过 ping
        s_active = QuotaSnapshot("fake", "a", windows=[Window("5h", "5h", 10, int(now_real + 3000), 18000)])
        p1 = MultiFake([s_active, s_active])
        pipe1 = Pipeline([p1], self.store, self.bus, {})
        r1 = pipe1.ping_account(p1, p1.accounts()[0], skip_if_active=True, wait_expire_max_s=180)
        self.assertEqual(p1.ping_calls, 0)
        self.assertTrue(r1.ok)
        self.assertEqual(r1.verdict, "窗口未过期(跳过)")

        # 临期（剩余 30s <= 180s）→ 应等待过期 + 随机延迟后再 ping
        slept = []
        p2 = MultiFake([
            QuotaSnapshot("fake", "a", windows=[Window("5h", "5h", 10, int(now_real + 30), 18000)]),
            QuotaSnapshot("fake", "a", windows=[Window("5h", "5h", 0, int(now_real + 18050), 18000)]),
        ])
        pipe2 = Pipeline([p2], self.store, self.bus, {})
        r2 = pipe2.ping_account(p2, p2.accounts()[0], skip_if_active=True,
                                wait_expire_max_s=180, post_expire_delay_s=(20, 40),
                                sleep_fn=slept.append)
        self.assertEqual(p2.ping_calls, 1)
        self.assertEqual(len(slept), 1)
        self.assertGreaterEqual(slept[0], 45.0)
        self.assertLessEqual(slept[0], 75.0)
        self.assertEqual(r2.verdict, "锚定✔ 新窗口")

    def test_sample_staggers_same_provider_only(self):
        class ThreeAcctProvider(Provider):
            name = "agy"
            capabilities = {FREE_READ}

            def accounts(self):
                return [Account(f"u{i}", f"u{i}", {}) for i in range(3)]

            def read(self, account):
                return QuotaSnapshot(self.name, account.id, windows=[])

        p = ThreeAcctProvider({})
        slept = []
        pipe = Pipeline([p], self.store, self.bus, {"jobs": {"sample": {"stagger_s": [5, 10]}}})
        pipe.sample(sleep_fn=slept.append)
        self.assertEqual(len(slept), 2)
        self.assertTrue(all(5.0 <= s <= 10.0 for s in slept))

        # 手动 read_all 默认零等待
        slept.clear()
        pipe.read_all(sleep_fn=slept.append)
        self.assertEqual(slept, [])

    def test_dynamic_scheduler_root_chain_and_recovery(self):
        import datetime
        import random
        from core.scheduler import Scheduler

        tz = datetime.datetime.now().astimezone().tzinfo
        day = datetime.date(2026, 12, 14)
        early_ts = datetime.datetime(day.year, day.month, day.day, 4, 30, tzinfo=tz).timestamp()
        r1_done_ts = datetime.datetime(day.year, day.month, day.day, 5, 2, tzinfo=tz).timestamp()
        next_reset_ts = int(r1_done_ts + 18000)  # ~10:02

        class TwoAcctPing(Provider):
            name = "agy"
            capabilities = {FREE_READ, PING}

            def __init__(self):
                super().__init__({})
                self.pinged = []

            def accounts(self):
                return [Account("a1", "a1", {}), Account("a2", "a2", {})]

            def read(self, account):
                return QuotaSnapshot(self.name, account.id,
                                     windows=[Window("5h", "5h", 0, next_reset_ts, 18000)])

            def ping(self, account, budget_start):
                from core.models import PingResult
                self.pinged.append(account.id)
                return PingResult(self.name, account.id, True, f"{account.id} OK")

        p = TwoAcctPing()
        pipe = Pipeline([p], self.store, self.bus, {})
        finish_calls = []
        pipe.finish_round = lambda order=None: finish_calls.append(order)

        conf = {
            "jobs": {
                "ping_grid": {
                    "root_window": ["04:50", "05:10"],
                    "min_gap_s": 180,
                    "followup_delay_s": [20, 60],
                    "followup_min_gap_s": [30, 60],
                    "rounds_per_day": 4,
                    "cutoff_time": "21:30",
                    "skip_if_active": False,
                },
                "sample": {"interval_minutes": 120, "jitter_s": 300},
            }
        }

        cur = [early_ts]
        sched = Scheduler(pipe, self.store, conf, now_fn=lambda: cur[0], rng=random.Random(1))
        try:
            sample_job = sched.sched.get_job("sample")
            self.assertEqual(sample_job.trigger.jitter, 300)
            r1_jobs = [j for j in sched.sched.get_jobs() if j.id.startswith("ping_2026-12-14_r1_")]
            self.assertEqual(len(r1_jobs), 2)
            t_list = sorted(j.trigger.run_date.timestamp() for j in r1_jobs)
            self.assertGreaterEqual(t_list[1] - t_list[0], 179.9)

            # 模拟依次执行第 1 轮两个账号：第一个完成不推卡，第二个完成才推卡并均预约第 2 轮
            cur[0] = r1_done_ts
            j1, j2 = r1_jobs[0], r1_jobs[1]
            sched.sched.remove_job(j1.id)
            sched._run_account_ping(*j1.args)
            self.assertEqual(len(finish_calls), 0)

            sched.sched.remove_job(j2.id)
            sched._run_account_ping(*j2.args)
            self.assertEqual(len(finish_calls), 1)

            r2_jobs = [j for j in sched.sched.get_jobs() if j.id.startswith("ping_2026-12-14_r2_")]
            self.assertEqual(len(r2_jobs), 2)
            r2_times = sorted(j.trigger.run_date.timestamp() for j in r2_jobs)
            self.assertGreaterEqual(r2_times[0], next_reset_ts + 20.0)
            self.assertGreaterEqual(r2_times[1] - r2_times[0], 29.9)
        finally:
            sched.shutdown()

        # 模拟白天 09:00 重启：新 Scheduler 应从库中恢复第 2 轮预约
        midday_ts = datetime.datetime(day.year, day.month, day.day, 9, 0, tzinfo=tz).timestamp()
        sched2 = Scheduler(pipe, self.store, conf, now_fn=lambda: midday_ts, rng=random.Random(2))
        try:
            rec_jobs = [j for j in sched2.sched.get_jobs() if j.id.startswith("ping_2026-12-14_r2_")]
            self.assertEqual(len(rec_jobs), 2)
            for j in rec_jobs:
                self.assertGreaterEqual(j.trigger.run_date.timestamp(), next_reset_ts + 20.0)
        finally:
            sched2.shutdown()


def _make_fake_jwt(payload: dict) -> str:
    import base64, json
    raw = json.dumps(payload).encode("utf-8")
    seg = base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")
    return f"eyJhbGciOiJub25lIn0.{seg}.sig"


def _write_codex_auth(home: str, email: str, account_id: str, plan: str = "plus"):
    import json
    os.makedirs(home, exist_ok=True)
    tok = _make_fake_jwt({
        "email": email,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_plan_type": plan,
        },
    })
    with open(os.path.join(home, "auth.json"), "w", encoding="utf-8") as f:
        json.dump({"auth_mode": "chatgpt", "tokens": {"id_token": tok}}, f)


class TestCodexAutoDiscover(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "quota.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_homes_dedup_free_and_new_account(self):
        from providers.codex import CodexProvider
        h1 = os.path.join(self.tmp.name, "h1")
        h2 = os.path.join(self.tmp.name, "h2")
        _write_codex_auth(h1, "b@example.com", "acc-b", "plus")
        _write_codex_auth(h2, "b@example.com", "acc-b", "plus")

        codex = CodexProvider({
            "exe": "codex",
            "ignore_plans": ["free"],
            "homes": [
                {"codex_home": h1, "tags": ["windows"]},
                {"codex_home": h2, "tags": ["windows"]},
            ],
        })
        accts = codex.accounts()
        self.assertEqual([a.id for a in accts], ["b@example.com"])
        self.assertEqual(accts[0].conf["codex_home"], h1)

        # h2 切到 free 账号 -> 忽略；切到第三个 plus 账号 -> 自动发现
        _write_codex_auth(h2, "free@example.com", "acc-free", "free")
        self.assertEqual([a.id for a in codex.accounts()], ["b@example.com"])

        _write_codex_auth(h2, "c@example.com", "acc-c", "plus")
        self.assertEqual([a.id for a in codex.accounts()], ["b@example.com", "c@example.com"])

    def test_rpc_free_and_switch_ignored_and_not_recorded(self):
        from providers import codex as codex_mod
        from providers.codex import CodexProvider
        from core.bus import Bus
        from core.pipeline import Pipeline

        h1 = os.path.join(self.tmp.name, "h1")
        _write_codex_auth(h1, "a@example.com", "acc-a", "plus")
        codex = CodexProvider({
            "exe": "codex",
            "ignore_plans": ["free"],
            "homes": [{"codex_home": h1}],
        })
        codex.name = "codex"
        acct = codex.accounts()[0]

        orig = codex_mod.read_limits
        try:
            # 读数途中切号 -> ignored
            codex_mod.read_limits = lambda *a, **k: ({"accountId": "acc-other", "rateLimits": {"planType": "plus"}}, None)
            snap_sw = codex.read(acct)
            self.assertTrue(snap_sw.ignored)

            # RPC 实时降级为 free -> ignored 且缓存隐藏
            codex_mod.read_limits = lambda *a, **k: ({"accountId": "acc-a", "rateLimits": {"planType": "free"}}, None)
            pipe = Pipeline([codex], self.store, Bus(), {})
            pipe.read_all()
            self.assertEqual(self.store.latest(provider="codex", account="a@example.com"), [])
            self.assertEqual(codex.accounts(), [])

            # ping 也不记录 ping_runs
            res = pipe.ping_account(codex, acct)
            self.assertEqual(res.verdict, "已忽略(跳过)")
            self.assertIsNone(self.store.last_ping("codex", "a@example.com"))

            # auth.json 刷新（mtime 变化）后解除忽略缓存
            auth_p = os.path.join(h1, "auth.json")
            st = os.stat(auth_p)
            os.utime(auth_p, (st.st_atime, st.st_mtime + 10))
            self.assertEqual([a.id for a in codex.accounts()], ["a@example.com"])
        finally:
            codex_mod.read_limits = orig


if __name__ == "__main__":
    unittest.main()
