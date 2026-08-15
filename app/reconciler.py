"""Background loop that keeps local state in sync with Devin.

The dispatcher is fire-and-forget by nature: `POST /sessions` returns as soon as
the session exists, long before there is a PR. Everything an engineering leader
would actually want to know -- did it work, how long did it take, what came out
of it -- is produced here.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db, dispatcher
from .config import settings
from .devin import DevinClient, DevinError, classify
from .github import GitHubClient, GitHubError

log = logging.getLogger(__name__)


def _pr_url_from(session: dict, structured: dict) -> str | None:
    """Prefer the API's own PR field; fall back to what Devin reported."""
    pr = session.get("pull_request") or {}
    if isinstance(pr, dict) and pr.get("url"):
        return pr["url"]
    reported = (structured or {}).get("pr_url") or ""
    return reported or None


def _outcome_comment(status: str, structured: dict, pr_url: str | None,
                     failure_reason: str | None) -> str:
    outcome = (structured or {}).get("outcome", "unknown")
    summary = (structured or {}).get("summary", "")
    confidence = (structured or {}).get("confidence", "unknown")
    verification = (structured or {}).get("verification", "")
    notes = (structured or {}).get("human_review_notes", "")
    files = (structured or {}).get("files_changed") or []

    if status == "succeeded" and outcome == "fixed":
        header = "✅ **Remediation complete — pull request ready for review**"
    elif status == "succeeded" and outcome == "no_change_needed":
        header = "ℹ️ **No change needed**"
    elif status == "blocked":
        header = "⛔ **Blocked — needs a human decision**"
    elif status == "timed_out":
        header = "⏱️ **Session expired before completing**"
    else:
        header = "❌ **Remediation did not succeed**"

    lines = [header, ""]
    if summary:
        lines += [summary, ""]
    if pr_url:
        lines += [f"**Pull request:** {pr_url}", ""]
    if files:
        shown = "\n".join(f"- `{f}`" for f in files[:15])
        extra = f"\n- …and {len(files) - 15} more" if len(files) > 15 else ""
        lines += ["**Files changed:**", shown + extra, ""]
    if verification:
        lines += [f"**Verification:** {verification}", ""]
    if notes:
        lines += [f"**Reviewer must check:** {notes}", ""]
    if failure_reason:
        lines += [f"**Reason:** {failure_reason}", ""]
    lines += [
        f"_Agent-reported confidence: **{confidence}**. "
        "This patch has not been merged — a human still owns that call._"
    ]
    return "\n".join(lines)


def reconcile_once(devin: DevinClient | None = None,
                   gh: GitHubClient | None = None) -> dict:
    """One pass over every in-flight session. Returns a small summary."""
    owns_clients = devin is None
    devin = devin or DevinClient()
    gh = gh or GitHubClient()
    summary = {"checked": 0, "transitioned": 0, "errors": 0}

    try:
        rows = db.in_flight()
        for row in rows:
            summary["checked"] += 1
            rid = row["id"]
            session_id = row["session_id"]

            if session_id.startswith("dry-run-"):
                continue

            try:
                session = devin.get_session(session_id)
            except DevinError as exc:
                log.warning("poll failed for %s: %s", session_id, exc)
                db.log_event(rid, "poll_error", str(exc))
                summary["errors"] += 1
                continue

            status, failure_reason = classify(session)
            structured = session.get("structured_output") or {}
            pr_url = _pr_url_from(session, structured)
            previous = row["status"]

            # Watchdog: a session that never reaches a terminal state would
            # otherwise be polled forever and quietly consume budget.
            if status == "running" and row["dispatched_at"]:
                dispatched = datetime.fromisoformat(row["dispatched_at"])
                age = datetime.now(timezone.utc) - dispatched
                if age > timedelta(minutes=settings.session_timeout_minutes):
                    status = "timed_out"
                    failure_reason = (
                        f"No terminal state after {settings.session_timeout_minutes} "
                        f"minutes (still {session.get('status_enum')})"
                    )

            db.update_from_session(
                rid,
                status=status,
                status_enum=session.get("status_enum"),
                pr_url=pr_url,
                structured_output=structured or None,
                failure_reason=failure_reason,
            )

            if status == previous:
                continue

            summary["transitioned"] += 1
            db.log_event(rid, f"status:{status}", {
                "from": previous,
                "session_id": session_id,
                "pr_url": pr_url,
            })
            log.info("issue #%s: %s -> %s", row["issue_number"], previous, status)

            if status in db.TERMINAL_STATUSES or status == "blocked":
                _report_outcome(gh, row, status, structured, pr_url, failure_reason)
    finally:
        if owns_clients:
            devin.close()
            gh.close()

    return summary


def _report_outcome(gh, row, status, structured, pr_url, failure_reason) -> None:
    """Write the result back to the issue. Never fatal."""
    number = row["issue_number"]
    try:
        gh.comment(number, _outcome_comment(status, structured, pr_url, failure_reason))
        label = {
            "succeeded": "devin-fixed",
            "blocked": "devin-blocked",
        }.get(status, "devin-failed")
        # Clear every other outcome label, not just the in-progress one. A
        # session can move blocked -> succeeded (Devin parks a finished session
        # awaiting input, then we re-read its verdict), and leaving the earlier
        # label behind puts contradictory state on the issue.
        for stale in {"devin-in-progress", "devin-fixed", "devin-failed",
                      "devin-blocked"} - {label}:
            gh.remove_label(number, stale)
        gh.add_labels(number, [label])
    except GitHubError:
        log.warning("could not write outcome to issue #%s", number, exc_info=True)


def poll_github_issues(gh: GitHubClient | None = None) -> list[dict]:
    """Fallback trigger for environments with no inbound webhook path.

    Scans open issues carrying the trigger label and dispatches any this
    pipeline has not seen. Idempotent by construction -- `dispatch_issue`
    deduplicates against the database, so overlapping with the webhook is safe.
    """
    owns = gh is None
    gh = gh or GitHubClient()
    results = []
    try:
        issues = gh.list_issues(labels=settings.trigger_label)
        for issue in issues:
            if db.get_by_issue(settings.github_repo, issue["number"]):
                continue
            results.append(dispatcher.dispatch_issue(issue, gh=gh))
    except GitHubError as exc:
        log.warning("issue poll failed: %s", exc)
    finally:
        if owns:
            gh.close()
    return results


class Reconciler(threading.Thread):
    """Runs reconciliation, issue polling, and claim recovery on a timer."""

    daemon = True

    def __init__(self) -> None:
        super().__init__(name="reconciler")
        self._stop = threading.Event()
        self._last_issue_poll = 0.0

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        log.info(
            "reconciler started (every %ss, issue polling %s)",
            settings.reconcile_interval_seconds,
            "on" if settings.poll_issues else "off",
        )
        while not self._stop.is_set():
            try:
                reconcile_once()
                dispatcher.release_stuck_claims()

                now = time.monotonic()
                due = now - self._last_issue_poll >= settings.poll_issues_interval_seconds
                if settings.poll_issues and due:
                    self._last_issue_poll = now
                    poll_github_issues()
            except Exception:
                # A background thread that dies takes the whole pipeline's
                # observability with it, so nothing is allowed to escape.
                log.exception("reconcile cycle failed")

            self._stop.wait(settings.reconcile_interval_seconds)
