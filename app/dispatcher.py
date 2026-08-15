"""Turns a labelled GitHub issue into a managed Devin session.

Every path into the system (webhook, issue poller, manual replay) funnels
through `dispatch_issue`, so the concurrency cap, deduplication, and audit
trail apply uniformly no matter what triggered the work.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from . import db
from .config import settings
from .devin import DevinClient, DevinError
from .github import GitHubClient, GitHubError
from .prompts import build_remediation_prompt

log = logging.getLogger(__name__)

# Issue labels we understand, mapped to the guidance block used in the prompt.
CATEGORY_LABELS = {
    "dependencies": "dependency",
    "dependency": "dependency",
    "security": "security",
    "vulnerability": "security",
    "code-quality": "code_quality",
    "tech-debt": "code_quality",
}

SEVERITY_LABELS = {"critical", "high", "medium", "low"}


def categorize(issue: dict[str, Any]) -> tuple[str, str]:
    """Derive (category, severity) from an issue's labels."""
    names = {label["name"].lower() for label in issue.get("labels", [])}
    category = "default"
    for name in names:
        if name in CATEGORY_LABELS:
            category = CATEGORY_LABELS[name]
            break
    severity = next((n for n in names if n in SEVERITY_LABELS), "unknown")
    return category, severity


def should_dispatch(issue: dict[str, Any]) -> bool:
    names = {label["name"].lower() for label in issue.get("labels", [])}
    return settings.trigger_label.lower() in names


def dispatch_issue(
    issue: dict[str, Any],
    *,
    devin: DevinClient | None = None,
    gh: GitHubClient | None = None,
) -> dict[str, Any]:
    """Create a Devin session for one issue.

    Returns a small result dict describing what happened. Never raises for
    ordinary refusals (already claimed, at capacity) -- those are normal
    operating conditions that the caller reports rather than crashes on.
    """
    number = issue["number"]
    title = issue.get("title", "")
    body = issue.get("body") or ""
    url = issue.get("html_url", "")
    repo = settings.github_repo

    if not should_dispatch(issue):
        return {"action": "skipped", "reason": f"missing '{settings.trigger_label}' label"}

    category, severity = categorize(issue)

    existing = db.get_by_issue(repo, number)
    if existing is not None:
        return {
            "action": "skipped",
            "reason": "already tracked",
            "status": existing["status"],
            "session_id": existing["session_id"],
        }

    active = db.count_active()
    if active >= settings.max_concurrent_sessions:
        # Leave it unclaimed; the poller will pick it up when capacity frees up.
        log.info("at capacity (%s active), deferring issue #%s", active, number)
        return {"action": "deferred", "reason": f"at capacity ({active} running)"}

    rid = db.claim_issue(
        repo=repo,
        issue_number=number,
        issue_title=title,
        issue_url=url,
        category=category,
        severity=severity,
    )
    if rid is None:
        return {"action": "skipped", "reason": "raced with another dispatcher"}

    db.log_event(rid, "claimed", {"issue": number, "category": category})

    prompt = build_remediation_prompt(
        repo=repo,
        issue_number=number,
        issue_title=title,
        issue_body=body,
        category=category,
    )

    if settings.dry_run:
        db.mark_dispatched(rid, f"dry-run-{number}", "https://app.devin.ai/sessions/dry-run")
        db.log_event(rid, "dispatched", {"dry_run": True})
        return {"action": "dispatched", "dry_run": True, "remediation_id": rid}

    devin = devin or DevinClient()
    try:
        session = devin.create_session(
            prompt,
            title=f"[autofix] #{number} {title}"[:200],
            tags=["autofix", f"issue-{number}", category, severity],
            max_acu_limit=settings.devin_max_acu,
        )
    except DevinError as exc:
        log.exception("failed to create session for issue #%s", number)
        db.set_status(rid, "failed", f"session creation failed: {exc}")
        db.log_event(rid, "dispatch_failed", str(exc))
        return {"action": "error", "reason": str(exc), "remediation_id": rid}

    session_id = session["session_id"]
    session_url = session.get("url", "")
    db.mark_dispatched(rid, session_id, session_url)
    db.log_event(rid, "dispatched", {"session_id": session_id, "url": session_url})
    log.info("issue #%s -> session %s", number, session_id)

    # Post the session link back onto the issue so the trail is visible to
    # anyone watching the repo, not just to operators of this service.
    gh = gh or GitHubClient()
    try:
        gh.comment(
            number,
            f"🤖 **Autonomous remediation started**\n\n"
            f"A Devin session has been dispatched for this issue.\n\n"
            f"| | |\n|---|---|\n"
            f"| Session | [`{session_id}`]({session_url}) |\n"
            f"| Category | `{category}` |\n"
            f"| ACU limit | `{settings.devin_max_acu}` |\n\n"
            f"Progress will be posted here. A pull request will be opened for "
            f"human review — this pipeline never merges anything on its own.",
        )
        gh.add_labels(number, ["devin-in-progress"])
    except GitHubError:
        # A failed comment must not fail the remediation; the session is live.
        log.warning("could not comment on issue #%s", number, exc_info=True)

    return {
        "action": "dispatched",
        "remediation_id": rid,
        "session_id": session_id,
        "session_url": session_url,
        "category": category,
    }


def release_stuck_claims(older_than_minutes: int = 15) -> int:
    """Release rows claimed but never dispatched, so they can be retried.

    A crash between `claim_issue` and `mark_dispatched` would otherwise leave an
    issue claimed forever and silently un-remediated -- the failure mode that
    matters most here, because it is invisible. Deleting the claim lets the
    poller pick the issue up again on its next pass.

    Issues deferred for capacity are never claimed at all, so they need no
    recovery: the poller simply re-sees them once a slot frees up.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=older_than_minutes)
    released = 0
    for row in db.pending():
        created = datetime.fromisoformat(row["created_at"])
        if created < cutoff:
            db.log_event(row["id"], "claim_released", {"issue": row["issue_number"]})
            db.delete_remediation(row["id"])
            released += 1
    if released:
        log.warning("released %s stuck claim(s) for retry", released)
    return released
