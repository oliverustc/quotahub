"""SQLite 持久层：快照历史、事件、ping 记录、kv 状态。唯一认识存储的模块。
账号键为 (provider, 邮箱)：同一邮箱可跨服务复用，provider 前缀保证不撞键。"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing, contextmanager

from .models import QuotaSnapshot, Event, PingResult

_SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots(
  ts REAL, provider TEXT, account TEXT, window_id TEXT,
  used_percent REAL, resets_at INTEGER, span_seconds INTEGER,
  plan TEXT, ok INTEGER, error TEXT, label TEXT
);
CREATE INDEX IF NOT EXISTS idx_snap ON snapshots(account, window_id, ts);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, type TEXT, level TEXT,
  provider TEXT, account TEXT, text TEXT, data TEXT
);
CREATE TABLE IF NOT EXISTS ping_runs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, provider TEXT, account TEXT,
  ok INTEGER, verdict TEXT, message TEXT, duration_s REAL, attempts INTEGER
);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE IF NOT EXISTS snap_meta(
  ts REAL, provider TEXT, account TEXT, plan TEXT, credits TEXT, ok INTEGER, error TEXT
);
CREATE INDEX IF NOT EXISTS idx_meta ON snap_meta(account, ts);
"""


class Store:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self._local = threading.local()
        self._path = path
        with self._conn() as c:
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(_SCHEMA)
            for stmt in ("ALTER TABLE snapshots ADD COLUMN label TEXT",
                         "ALTER TABLE snapshots ADD COLUMN remaining REAL",
                         "ALTER TABLE snapshots ADD COLUMN total REAL",
                         "ALTER TABLE snapshots ADD COLUMN unit TEXT",
                         "ALTER TABLE events ADD COLUMN key TEXT",
                         "ALTER TABLE events ADD COLUMN pinned INTEGER DEFAULT 0",
                         "ALTER TABLE events ADD COLUMN dismissed INTEGER DEFAULT 0"):
                try:
                    c.execute(stmt)
                except sqlite3.OperationalError:
                    pass   # 旧库已有该列
            c.execute("UPDATE events SET key='legacy-'||id WHERE key IS NULL")
            c.executescript("""
                CREATE INDEX IF NOT EXISTS idx_snap_pa ON snapshots(provider, account, window_id, ts);
                CREATE INDEX IF NOT EXISTS idx_meta_pa ON snap_meta(provider, account, ts);
                CREATE INDEX IF NOT EXISTS idx_events_key ON events(key);
            """)

    @contextmanager
    def _conn(self):
        c = getattr(self._local, "c", None)
        if c is not None:
            yield c
            return
        with closing(sqlite3.connect(self._path, timeout=30)) as c, c:
            c.row_factory = sqlite3.Row
            yield c

    @contextmanager
    def transaction(self):
        """同一线程内的 Store 操作共享一笔写事务。"""
        with self._conn() as c:
            c.execute("BEGIN IMMEDIATE")
            self._local.c = c
            try:
                yield
            finally:
                del self._local.c

    def add_snapshot(self, s: QuotaSnapshot):
        rows = [(s.fetched_at, s.provider, s.account, w.id, w.used_percent,
                 w.resets_at or None, w.span_seconds, s.plan, int(s.ok), s.error, w.label,
                 w.remaining, w.total, w.unit)
                for w in s.windows] or [(s.fetched_at, s.provider, s.account, None,
                                         None, None, None, s.plan, int(s.ok), s.error, None,
                                         None, None, None)]
        with self._conn() as c:
            c.executemany("INSERT INTO snapshots(ts,provider,account,window_id,used_percent,"
                          "resets_at,span_seconds,plan,ok,error,label,remaining,total,unit) "
                          "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
            c.execute("INSERT INTO snap_meta VALUES(?,?,?,?,?,?,?)",
                      (s.fetched_at, s.provider, s.account, s.plan,
                       json.dumps(s.credits, ensure_ascii=False) if s.credits else None,
                       int(s.ok), s.error))

    def latest_meta(self, provider: str, account: str, ok_only: bool = False) -> dict | None:
        q = "SELECT * FROM snap_meta WHERE provider=? AND account=?"
        if ok_only:
            q += " AND ok=1"
        q += " ORDER BY ts DESC LIMIT 1"
        with self._conn() as c:
            r = c.execute(q, (provider, account)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["credits"] = json.loads(d["credits"]) if d["credits"] else None
        return d

    def latest(self, provider: str | None = None, account: str | None = None,
               ok_only: bool = False) -> list[dict]:
        sub_where = " WHERE ok=1" if ok_only else ""
        q = ("SELECT s.* FROM snapshots s JOIN (SELECT provider, account, MAX(ts) mt "
             f"FROM snapshots{sub_where} GROUP BY provider, account) t "
             "ON s.provider=t.provider AND s.account=t.account AND s.ts=t.mt")
        conds, args = [], []
        if ok_only:
            conds.append("s.ok=1")
        if provider:
            conds.append("s.provider=?")
            args.append(provider)
        if account:
            conds.append("s.account=?")
            args.append(account)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        with self._conn() as c:
            return [dict(r) for r in c.execute(q, args)]

    def history(self, provider: str, account: str, window_id: str, since: float) -> list[dict]:
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT ts, used_percent, resets_at, remaining, unit FROM snapshots "
                "WHERE provider=? AND account=? AND window_id=? AND ts>=? AND ok=1 ORDER BY ts",
                (provider, account, window_id, since))]

    def prev_balance_snapshot(self, provider: str, account: str, window_id: str,
                              before_ts: float) -> dict | None:
        with self._conn() as c:
            r = c.execute(
                "SELECT ts, remaining FROM snapshots "
                "WHERE provider=? AND account=? AND window_id=? "
                "AND ts<? AND ok=1 AND remaining IS NOT NULL "
                "ORDER BY ts DESC LIMIT 1",
                (provider, account, window_id, before_ts),
            ).fetchone()
        return dict(r) if r else None

    def prev_window_snapshot(self, provider: str, account: str, window_id: str,
                             resets_at: int, before_ts: float) -> dict | None:
        with self._conn() as c:
            r = c.execute(
                "SELECT ts, used_percent FROM snapshots "
                "WHERE provider=? AND account=? AND window_id=? AND resets_at=? "
                "AND ts<? AND ok=1 AND used_percent IS NOT NULL "
                "ORDER BY ts DESC LIMIT 1",
                (provider, account, window_id, resets_at, before_ts),
            ).fetchone()
        return dict(r) if r else None

    def add_event(self, ev: Event):
        with self._conn() as c:
            c.execute("INSERT INTO events(ts,type,level,provider,account,text,data,key) "
                      "VALUES(?,?,?,?,?,?,?,?)",
                      (ev.ts, ev.type, ev.level, ev.provider, ev.account, ev.text,
                       json.dumps(ev.data, ensure_ascii=False), ev.key))

    def recent_events(self, limit: int = 100) -> list[dict]:
        with self._conn() as c:
            rows = [dict(r) for r in c.execute(
                "SELECT * FROM events WHERE dismissed=0 ORDER BY pinned DESC, id DESC LIMIT ?",
                (limit,))]
        for r in rows:
            r["data"] = json.loads(r["data"] or "{}")
        return rows

    def pin_event(self, key: str, pinned: bool):
        with self._conn() as c:
            c.execute("UPDATE events SET pinned=? WHERE key=?", (int(pinned), key))

    def dismiss_event(self, key: str):
        with self._conn() as c:
            c.execute("UPDATE events SET dismissed=1 WHERE key=?", (key,))

    def dismiss_unpinned_events(self) -> int:
        with self._conn() as c:
            cur = c.execute("UPDATE events SET dismissed=1 WHERE dismissed=0 AND pinned=0")
            return cur.rowcount

    def add_ping(self, p: PingResult):
        with self._conn() as c:
            c.execute("INSERT INTO ping_runs(ts,provider,account,ok,verdict,message,duration_s,attempts) "
                      "VALUES(?,?,?,?,?,?,?,?)",
                      (time.time(), p.provider, p.account, int(p.ok), p.verdict,
                       p.message, p.duration_s, p.attempts))

    def last_ping(self, provider: str, account: str) -> dict | None:
        with self._conn() as c:
            r = c.execute("SELECT * FROM ping_runs WHERE provider=? AND account=? ORDER BY id DESC LIMIT 1",
                          (provider, account)).fetchone()
        return dict(r) if r else None

    def kv_get(self, key: str, default=None):
        with self._conn() as c:
            r = c.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return json.loads(r["v"]) if r else default

    def kv_set(self, key: str, value):
        with self._conn() as c:
            c.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                      (key, json.dumps(value, ensure_ascii=False)))

    def prune(self, retention_days: int):
        cutoff = time.time() - retention_days * 86400
        with self._conn() as c:
            c.execute("DELETE FROM snapshots WHERE ts<?", (cutoff,))
            c.execute("DELETE FROM events WHERE ts<? AND pinned=0", (cutoff,))
            c.execute("DELETE FROM ping_runs WHERE ts<?", (cutoff,))
            c.execute("DELETE FROM snap_meta WHERE ts<?", (cutoff,))
