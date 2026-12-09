"""HTTP surface: POST /process (the graded contract) plus a small API for the cockpit."""
import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from . import config, seed
from .pipeline import Pipeline
from .store import Store

log = logging.getLogger("trackaroo")
settings = config.load()
store = Store(settings.store_path)


async def keep_warm(http: httpx.AsyncClient, url: str, every_s: float = 540):
    """Free hosts put idle services to sleep (Render: after 15 min), and waking one takes ~50 s.
    With KEEP_WARM_URL set to this service's public /health, a ping every 9 min keeps it awake."""
    while True:
        await asyncio.sleep(every_s)
        try:
            await http.get(url, timeout=20)
        except Exception as e:  # a missed ping only means the next request may be slow
            log.warning("keep-warm ping failed: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with httpx.AsyncClient(limits=httpx.Limits(max_connections=64, max_keepalive_connections=32)) as http:
        app.state.pipeline = Pipeline(settings, http, store)
        warm = os.getenv("KEEP_WARM_URL", "").strip()
        task = asyncio.create_task(keep_warm(http, warm)) if warm else None
        sync = None
        if os.getenv("DEMO_SEED", "").strip() == "1":  # hosted demo only: never in compose or graded runs
            records = seed.read()
            if seed.load_into(store, records):
                sync = asyncio.create_task(seed.sync_mock(http, settings.mock_tools_url, records))
        yield
        for t in (task, sync):
            if t:
                t.cancel()


app = FastAPI(title="Trackaroo Service Desk Agent", lifespan=lifespan)


@app.middleware("http")
async def always_fresh_pages(request: Request, call_next):
    """Pages and results.json change on every deploy; make browsers revalidate instead of showing a stale copy."""
    resp = await call_next(request)
    if resp.headers.get("content-type", "").startswith("text/html") or request.url.path.endswith("results.json"):
        resp.headers["Cache-Control"] = "no-cache"
    return resp


@app.post("/process")
async def process(request: Request):
    try:
        thread = await request.json()
    except ValueError:
        raise HTTPException(400, "body must be a JSON thread")
    if not isinstance(thread, dict) or not isinstance(thread.get("messages"), list) or not thread.get("messages"):
        raise HTTPException(422, "thread needs thread_id, now and a non-empty messages list")
    return JSONResponse(await request.app.state.pipeline.process(thread))


@app.get("/health")
async def health():
    first = settings.chain[0]
    return {"status": "ok", "provider": first.provider, "model": first.model,
            "chain": [ep.label for ep in settings.chain]}


@app.get("/api/tickets")
async def tickets(limit: int = 200):
    return {"items": store.recent(limit)}


@app.get("/api/tickets/{thread_id}")
async def ticket(thread_id: str):
    rec = store.get(thread_id)
    if not rec:
        raise HTTPException(404, "unknown thread")
    return rec


@app.post("/api/tickets/{thread_id}/handover")
async def handover(thread_id: str):
    rec = store.handover(thread_id)
    if not rec:
        raise HTTPException(404, "unknown thread")
    return {"ok": True, "handover": rec["handover"]}


@app.post("/api/tickets/{thread_id}/lane")
async def lane(thread_id: str, request: Request):
    try:
        body = await request.json()
        rec = store.set_lane(thread_id, (body or {}).get("lane"))
    except ValueError as e:
        raise HTTPException(422, str(e))
    if not rec:
        raise HTTPException(404, "unknown thread")
    return {"ok": True, "lane": rec.get("lane"), "handover": rec["handover"]}


@app.get("/api/stats")
async def stats(request: Request):
    return {**store.stats(), "llm": request.app.state.pipeline.llm.stats,
            "provider": settings.chain[0].provider, "model": settings.chain[0].model,
            "chain": [ep.label for ep in settings.chain]}


_samples = Path(__file__).resolve().parent.parent / "samples"


@app.get("/api/samples")
async def samples():
    out = []
    for f in sorted(_samples.glob("*.json")):
        t = json.loads(f.read_text(encoding="utf-8"))
        first = next((m["text"] for m in t["messages"] if m["sender"] == "customer"), "")
        out.append({"thread_id": t["thread_id"], "messages": len(t["messages"]), "preview": first[:140], "thread": t})
    return {"items": out}


@app.get("/app", include_in_schema=False)
async def app_redirect():
    # Without this, bare /app falls through to the landing mount at / and 404s.
    return RedirectResponse("/app/", status_code=307)


# Cockpit (/app) and landing page (/) are static builds, mounted when present.
_web = Path(__file__).resolve().parent.parent / "web"
if (_web / "app").is_dir():
    app.mount("/app", StaticFiles(directory=_web / "app", html=True), name="cockpit")
if (_web / "landing").is_dir():
    app.mount("/", StaticFiles(directory=_web / "landing", html=True), name="landing")
