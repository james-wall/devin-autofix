"""FastAPI application: webhook intake, dashboard, and metrics."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from contextlib import asynccontextmanager

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from . import db, dispatcher, metrics, reconciler
from .config import settings
from .dashboard import render_dashboard

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s %(name)-22s %(message)s",
)
log = logging.getLogger("autofix")

_reconciler: reconciler.Reconciler | None = None


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _reconciler
    db.init(settings.db_path)

    problems = settings.validate()
    for problem in problems:
        log.warning("config: %s", problem)

    _reconciler = reconciler.Reconciler()
    _reconciler.start()
    log.info("autofix pipeline up — repo=%s trigger-label=%s",
             settings.github_repo, settings.trigger_label)
    yield
    if _reconciler:
        _reconciler.stop()


app = FastAPI(title="Devin Autofix Pipeline", lifespan=lifespan)


def _verify_signature(body: bytes, signature: str | None) -> None:
    """Validate GitHub's HMAC-SHA256 webhook signature.

    Without this the endpoint is an open door to spending money: anyone who can
    reach it could trigger unbounded Devin sessions.
    """
    if not settings.webhook_secret:
        log.warning("GITHUB_WEBHOOK_SECRET unset — accepting unverified webhook")
        return
    if not signature:
        raise HTTPException(status_code=401, detail="missing X-Hub-Signature-256")
    expected = "sha256=" + hmac.new(
        settings.webhook_secret.encode(), body, hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(expected, signature):
        raise HTTPException(status_code=401, detail="signature mismatch")


@app.post("/webhook/github")
async def github_webhook(
    request: Request,
    background: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
):
    body = await request.body()
    _verify_signature(body, x_hub_signature_256)

    try:
        payload = json.loads(body)
    except ValueError:
        raise HTTPException(status_code=400, detail="body is not JSON")

    if x_github_event == "ping":
        return {"ok": True, "pong": True}

    if x_github_event != "issues":
        return {"ok": True, "ignored": f"event '{x_github_event}'"}

    action = payload.get("action")
    issue = payload.get("issue") or {}
    if action not in {"opened", "labeled", "reopened"}:
        return {"ok": True, "ignored": f"action '{action}'"}

    if not dispatcher.should_dispatch(issue):
        return {"ok": True, "ignored": f"no '{settings.trigger_label}' label"}

    # Dispatch off the request path: GitHub times webhooks out at 10s and
    # session creation plus the issue comment can exceed that. Returning 202
    # immediately also stops GitHub retrying and duplicating work.
    background.add_task(_dispatch_safely, issue)
    return JSONResponse(
        status_code=202,
        content={"ok": True, "accepted": issue.get("number")},
    )


def _dispatch_safely(issue: dict) -> None:
    try:
        result = dispatcher.dispatch_issue(issue)
        log.info("webhook dispatch #%s -> %s", issue.get("number"), result.get("action"))
    except Exception:
        log.exception("dispatch failed for issue #%s", issue.get("number"))


@app.get("/", response_class=HTMLResponse)
async def dashboard():
    return render_dashboard(metrics.snapshot(), db.all_remediations(50),
                            db.recent_events(25))


@app.get("/api/metrics")
async def api_metrics():
    return metrics.snapshot()


@app.get("/metrics", response_class=PlainTextResponse)
async def prometheus():
    return metrics.prometheus_text()


@app.get("/api/remediations")
async def api_remediations():
    return [dict(row) for row in db.all_remediations(200)]


@app.get("/healthz")
async def healthz():
    alive = _reconciler is not None and _reconciler.is_alive()
    return JSONResponse(
        status_code=200 if alive else 503,
        content={"ok": alive, "reconciler_alive": alive,
                 "config_problems": settings.validate()},
    )


@app.post("/api/scan")
async def trigger_scan(background: BackgroundTasks):
    """Manually fire the scheduled scanner (same code path as the cron job)."""
    from .scanner import run_scan

    background.add_task(run_scan)
    return {"ok": True, "started": True}


@app.post("/api/poll")
async def trigger_poll():
    """Force an immediate issue poll instead of waiting for the timer."""
    results = reconciler.poll_github_issues()
    return {"ok": True, "dispatched": results}
