"""Aggregations behind the dashboard and the /metrics endpoint.

Framed to answer one question: "if I were an engineering leader, how would I
know this is working?" That means outcome rates and cycle time, not request
counts -- and it means counting an autonomous attempt as a success only when it
produced something a human could actually merge.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from statistics import median
from typing import Any

from . import db
from .config import settings


def _parse(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts)
    except ValueError:
        return None


def _minutes_between(start: str | None, end: str | None) -> float | None:
    a, b = _parse(start), _parse(end)
    if not a or not b:
        return None
    return round((b - a).total_seconds() / 60, 1)


def snapshot() -> dict[str, Any]:
    rows = db.all_remediations(limit=1000)
    total = len(rows)

    by_status: dict[str, int] = {}
    for row in rows:
        by_status[row["status"]] = by_status.get(row["status"], 0) + 1

    succeeded = by_status.get("succeeded", 0)
    failed = by_status.get("failed", 0)
    timed_out = by_status.get("timed_out", 0)
    blocked = by_status.get("blocked", 0)
    running = by_status.get("running", 0)
    pending = by_status.get("pending", 0)

    # Only sessions that reached a verdict count toward the rate. Including
    # in-flight work would make the number drift for reasons unrelated to
    # quality.
    resolved = succeeded + failed + timed_out + blocked
    success_rate = round(100 * succeeded / resolved, 1) if resolved else None

    # PR yield is the number an engineering leader actually feels: of the
    # issues we attempted, how many produced a reviewable patch?
    with_pr = sum(1 for row in rows if row["pr_url"])
    pr_yield = round(100 * with_pr / resolved, 1) if resolved else None

    durations = [
        m for m in (
            _minutes_between(r["dispatched_at"], r["completed_at"]) for r in rows
        ) if m is not None
    ]
    lead_times = [
        m for m in (
            _minutes_between(r["created_at"], r["completed_at"]) for r in rows
        ) if m is not None
    ]

    confidences: dict[str, int] = {}
    for row in rows:
        if row["status"] != "succeeded":
            continue
        try:
            out = json.loads(row["structured_output"] or "{}")
        except (ValueError, TypeError):
            continue
        c = out.get("confidence")
        if c:
            confidences[c] = confidences.get(c, 0) + 1

    by_category: dict[str, dict[str, int]] = {}
    for row in rows:
        bucket = by_category.setdefault(
            row["category"], {"total": 0, "succeeded": 0, "with_pr": 0}
        )
        bucket["total"] += 1
        if row["status"] == "succeeded":
            bucket["succeeded"] += 1
        if row["pr_url"]:
            bucket["with_pr"] += 1

    stale = 0
    now = datetime.now(timezone.utc)
    for row in rows:
        if row["status"] != "running":
            continue
        dispatched = _parse(row["dispatched_at"])
        if dispatched:
            age_min = (now - dispatched).total_seconds() / 60
            if age_min > settings.session_timeout_minutes:
                stale += 1

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repo": settings.github_repo,
        "totals": {
            "tracked": total,
            "resolved": resolved,
            "succeeded": succeeded,
            "failed": failed,
            "timed_out": timed_out,
            "blocked": blocked,
            "running": running,
            "pending": pending,
            "prs_opened": with_pr,
            "stale_sessions": stale,
        },
        "rates": {
            "success_rate_pct": success_rate,
            "pr_yield_pct": pr_yield,
        },
        "duration_minutes": {
            "median_session": round(median(durations), 1) if durations else None,
            "median_issue_to_resolution": round(median(lead_times), 1) if lead_times else None,
            "samples": len(durations),
        },
        "confidence_of_successes": confidences,
        "by_category": by_category,
        "capacity": {
            "max_concurrent": settings.max_concurrent_sessions,
            "in_use": running,
            "acu_limit_per_session": settings.devin_max_acu,
        },
    }


def prometheus_text() -> str:
    """Expose the same numbers in Prometheus exposition format.

    Included so the pipeline can be scraped by whatever the team already runs,
    rather than requiring anyone to look at this service's own dashboard.
    """
    s = snapshot()
    t = s["totals"]
    lines = [
        "# HELP autofix_remediations_total Issues tracked by the pipeline.",
        "# TYPE autofix_remediations_total gauge",
        f"autofix_remediations_total {t['tracked']}",
        "# HELP autofix_remediations_by_status Remediations by terminal or live status.",
        "# TYPE autofix_remediations_by_status gauge",
    ]
    for status in ("succeeded", "failed", "timed_out", "blocked", "running", "pending"):
        lines.append(f'autofix_remediations_by_status{{status="{status}"}} {t[status]}')

    lines += [
        "# HELP autofix_pull_requests_opened PRs opened by autonomous sessions.",
        "# TYPE autofix_pull_requests_opened gauge",
        f"autofix_pull_requests_opened {t['prs_opened']}",
        "# HELP autofix_stale_sessions Sessions past the timeout with no verdict.",
        "# TYPE autofix_stale_sessions gauge",
        f"autofix_stale_sessions {t['stale_sessions']}",
    ]

    rate = s["rates"]["success_rate_pct"]
    if rate is not None:
        lines += [
            "# HELP autofix_success_rate_pct Share of resolved attempts that succeeded.",
            "# TYPE autofix_success_rate_pct gauge",
            f"autofix_success_rate_pct {rate}",
        ]
    med = s["duration_minutes"]["median_session"]
    if med is not None:
        lines += [
            "# HELP autofix_median_session_minutes Median dispatch-to-verdict time.",
            "# TYPE autofix_median_session_minutes gauge",
            f"autofix_median_session_minutes {med}",
        ]
    return "\n".join(lines) + "\n"
