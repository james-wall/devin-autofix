"""Tests for the parts where a bug is expensive.

Focus is on the decision logic -- what counts as success, what gets dispatched,
what gets deduplicated -- rather than on HTTP plumbing. A wrong answer in
`classify` silently reports failures as successes to an engineering leader,
which is the worst failure this system can have.
"""

from __future__ import annotations

import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app import db, metrics  # noqa: E402
from app.devin import classify  # noqa: E402
from app.dispatcher import categorize, should_dispatch  # noqa: E402
from app.scanner import build_issue, parse_pins, severity_of  # noqa: E402


@pytest.fixture(autouse=True)
def temp_db(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "test.db")
        # Each test gets its own connection, since db caches per-thread.
        import threading
        if hasattr(db._local, "conn"):
            db._local.conn.close()
            del db._local.conn
        db.init(path)
        yield path
        if hasattr(db._local, "conn"):
            db._local.conn.close()
            del db._local.conn


# --- classify ------------------------------------------------------------

def test_working_session_is_running():
    assert classify({"status_enum": "working"}) == ("running", None)


def test_finished_and_fixed_is_success():
    status, reason = classify({
        "status_enum": "finished",
        "structured_output": {"outcome": "fixed", "summary": "bumped urllib3"},
    })
    assert status == "succeeded"
    assert reason is None


def test_no_change_needed_is_success():
    status, _ = classify({
        "status_enum": "finished",
        "structured_output": {"outcome": "no_change_needed"},
    })
    assert status == "succeeded"


def test_finished_but_devin_reported_blocked_is_failure():
    """A session can end cleanly having achieved nothing. That is not success."""
    status, reason = classify({
        "status_enum": "finished",
        "structured_output": {"outcome": "blocked", "summary": "needs a decision"},
    })
    assert status == "failed"
    assert "blocked" in reason.lower()


def test_finished_without_structured_output_is_failure():
    status, reason = classify({"status_enum": "finished"})
    assert status == "failed"
    assert "structured output" in reason


def test_expired_session_is_timed_out():
    status, reason = classify({"status_enum": "expired"})
    assert status == "timed_out"
    assert reason


def test_blocked_enum_surfaces_as_blocked():
    status, reason = classify({"status_enum": "blocked"})
    assert status == "blocked"
    assert reason


def test_blocked_session_with_a_verdict_is_still_a_success():
    """Regression: observed against the live API on 2026-08-15.

    Devin opened a PR, filled in the schema with outcome=fixed, then parked the
    session in `blocked` awaiting further instruction. Reading status_enum
    first reported delivered work as "needs a human decision".
    """
    status, reason = classify({
        "status_enum": "blocked",
        "pull_request": {"url": "https://github.com/o/r/pull/9"},
        "structured_output": {"outcome": "fixed", "confidence": "high",
                              "summary": "bumped jaraco-context"},
    })
    assert status == "succeeded"
    assert reason is None


def test_blocked_session_reporting_failure_is_a_failure():
    status, reason = classify({
        "status_enum": "blocked",
        "structured_output": {"outcome": "failed", "summary": "could not build"},
    })
    assert status == "failed"
    assert "could not build" in reason


# --- dispatch gating -----------------------------------------------------

def _issue(*labels, number=1):
    return {
        "number": number,
        "title": "t",
        "body": "b",
        "html_url": "u",
        "labels": [{"name": n} for n in labels],
    }


def test_unlabelled_issue_is_not_dispatched():
    assert should_dispatch(_issue("bug")) is False


def test_trigger_label_opts_in():
    assert should_dispatch(_issue("devin-fix")) is True


def test_label_matching_is_case_insensitive():
    assert should_dispatch(_issue("Devin-Fix")) is True


def test_categorize_reads_category_and_severity():
    category, severity = categorize(_issue("devin-fix", "security", "high"))
    assert category == "security"
    assert severity == "high"


def test_categorize_defaults_when_unlabelled():
    category, severity = categorize(_issue("devin-fix"))
    assert category == "default"
    assert severity == "unknown"


# --- deduplication -------------------------------------------------------

def test_claim_is_idempotent():
    """The webhook and the poller can both see the same issue."""
    kwargs = dict(repo="o/r", issue_number=7, issue_title="t",
                  issue_url="u", category="security", severity="high")
    first = db.claim_issue(**kwargs)
    second = db.claim_issue(**kwargs)
    assert first is not None
    assert second is None


def test_in_flight_excludes_terminal_rows():
    rid = db.claim_issue(repo="o/r", issue_number=1, issue_title="t",
                         issue_url="u", category="security", severity="high")
    db.mark_dispatched(rid, "sess-1", "url")
    assert len(db.in_flight()) == 1
    db.set_status(rid, "succeeded")
    assert db.in_flight() == []


def test_completed_at_is_set_once():
    rid = db.claim_issue(repo="o/r", issue_number=2, issue_title="t",
                         issue_url="u", category="security", severity="high")
    db.mark_dispatched(rid, "s", "u")
    db.set_status(rid, "succeeded")
    first = db.get_by_issue("o/r", 2)["completed_at"]
    db.set_status(rid, "succeeded")
    assert db.get_by_issue("o/r", 2)["completed_at"] == first


# --- metrics -------------------------------------------------------------

def test_success_rate_ignores_in_flight_work():
    """In-flight sessions must not drag the rate down; only verdicts count."""
    for n, status in [(1, "succeeded"), (2, "failed"), (3, "running")]:
        rid = db.claim_issue(repo="o/r", issue_number=n, issue_title="t",
                             issue_url="u", category="security", severity="high")
        db.mark_dispatched(rid, f"s{n}", "u")
        if status != "running":
            db.set_status(rid, status)

    snap = metrics.snapshot()
    assert snap["totals"]["resolved"] == 2
    assert snap["rates"]["success_rate_pct"] == 50.0
    assert snap["totals"]["running"] == 1


def test_metrics_are_safe_when_empty():
    snap = metrics.snapshot()
    assert snap["rates"]["success_rate_pct"] is None
    assert snap["totals"]["tracked"] == 0
    assert metrics.prometheus_text().startswith("# HELP")


# --- scanner -------------------------------------------------------------

def test_parse_pins_handles_real_requirements_syntax():
    text = """
# comment line
--index-url https://example.com
urllib3==1.26.5
Flask==2.0.1  # inline comment
package-with-dash==3.1.0
conditional==1.0 ; python_version < "3.9"
notpinned>=2.0
"""
    pins = parse_pins(text)
    assert pins["urllib3"] == "1.26.5"
    assert pins["flask"] == "2.0.1"
    assert pins["package-with-dash"] == "3.1.0"
    assert pins["conditional"] == "1.0"
    assert "notpinned" not in pins


def test_severity_from_numeric_cvss_score():
    assert severity_of({"severity": [{"score": "9.8"}]}) == "critical"
    assert severity_of({"severity": [{"score": "7.5"}]}) == "high"
    assert severity_of({"severity": [{"score": "5.0"}]}) == "medium"


def test_severity_prefers_explicit_rating():
    assert severity_of({"database_specific": {"severity": "HIGH"}}) == "high"


def test_issue_body_carries_dedup_marker_and_fix_version():
    detail = {
        "id": "GHSA-xxxx",
        "summary": "Something bad",
        "affected": [{
            "package": {"name": "urllib3"},
            "ranges": [{"events": [{"introduced": "0"}, {"fixed": "1.26.19"}]}],
        }],
    }
    title, body, severity = build_issue(
        "urllib3", "1.26.5", ["GHSA-xxxx"], [detail], "requirements/base.txt"
    )
    assert "urllib3" in title
    assert "<!-- autofix-scanner:urllib3@1.26.5 -->" in body
    assert "1.26.19" in body
    assert "requirements/base.txt" in body


def test_issue_body_is_honest_when_no_fix_exists():
    detail = {"id": "GHSA-y", "summary": "No fix yet", "affected": []}
    _, body, _ = build_issue("pkg", "1.0", ["GHSA-y"], [detail], "requirements/base.txt")
    assert "No fixed version is listed upstream" in body
