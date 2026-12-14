"""FastAPI：只读面板 API + SSE 实时推送。/api/refresh 只触发免费读，绝不触发 ping。"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from core.models import Event
from core.summary import build_summary

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class _NoCacheStaticFiles(StaticFiles):
    async def get_response(self, path: str, scope):
        resp = await super().get_response(path, scope)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


def create_app(app) -> FastAPI:
    cache = {"ts": 0.0, "data": None}
    cache_lock = threading.Lock()
    refresh_busy = threading.Lock()
    clients: list[asyncio.Queue] = []

    def invalidate_cache():
        with cache_lock:
            cache["ts"] = 0.0

    @asynccontextmanager
    async def lifespan(_api: FastAPI):
        loop = asyncio.get_running_loop()

        def fanout(ev):
            for q in list(clients):
                try:
                    q.put_nowait(ev.to_dict())
                except asyncio.QueueFull:
                    pass

        def on_event(ev):
            invalidate_cache()
            try:
                loop.call_soon_threadsafe(fanout, ev)
            except RuntimeError:
                pass

        app.bus.subscribe(on_event)
        yield

    api = FastAPI(title="quota-hub", lifespan=lifespan)

    @api.middleware("http")
    async def _guard_post_csrf(request: Request, call_next):
        if request.method == "POST" and request.url.path.startswith("/api/"):
            if request.headers.get("x-requested-with") != "quota-hub":
                return JSONResponse({"detail": "missing X-Requested-With header"}, status_code=403)
        return await call_next(request)

    def summary_data():
        return build_summary(app.providers, app.store, app.scheduler)

    def summary():
        with cache_lock:
            if cache["data"] is None or time.time() - cache["ts"] > 30:
                cache["data"] = summary_data()
                cache["ts"] = time.time()
            return cache["data"]

    @api.get("/api/summary")
    def _summary():
        return summary()

    @api.get("/api/history")
    def _history(provider: str, account: str, window: str, hours: float = Query(24, le=24 * 30)):
        return app.store.history(provider, account, window, time.time() - hours * 3600)

    @api.get("/api/events")
    def _events(limit: int = Query(100, le=500)):
        return app.store.recent_events(limit)

    @api.post("/api/events/{key}/pin")
    def _pin(key: str, pinned: bool = True):
        app.store.pin_event(key, pinned)
        return {"ok": True}

    @api.post("/api/events/{key}/dismiss")
    def _dismiss(key: str):
        app.store.dismiss_event(key)
        return {"ok": True}

    @api.post("/api/events/clear")
    def _clear_events():
        cleared = app.store.dismiss_unpinned_events()
        return {"ok": True, "cleared": cleared}

    @api.post("/api/refresh")
    def _refresh():
        if not refresh_busy.acquire(blocking=False):
            return {"started": False, "reason": "busy"}

        def run():
            try:
                app.pipeline.read_all()
                app.bus.publish(Event("info", "手动刷新完成（零消耗）", data={"source": "manual_refresh"}))
            except Exception as e:
                app.bus.publish(Event("warn", f"手动刷新异常：{e}", level="warn", data={"source": "manual_refresh"}))
            finally:
                with cache_lock:
                    cache["ts"] = 0.0
                refresh_busy.release()

        threading.Thread(target=run, daemon=True).start()
        return {"started": True}

    @api.get("/api/stream")
    async def _stream():
        q: asyncio.Queue = asyncio.Queue(maxsize=200)
        clients.append(q)

        async def gen():
            try:
                yield "retry: 3000\n\n"
                while True:
                    try:
                        ev = await asyncio.wait_for(q.get(), timeout=15)
                        yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": hb\n\n"
            finally:
                clients.remove(q)

        return StreamingResponse(gen(), media_type="text/event-stream")

    api.mount("/static", _NoCacheStaticFiles(directory=STATIC), name="static")

    @api.get("/")
    def _index():
        return FileResponse(os.path.join(STATIC, "index.html"),
                            headers={"Cache-Control": "no-cache"})

    return api