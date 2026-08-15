"""Devin API client.

Wraps the handful of v1 endpoints this pipeline needs. The important design
choice lives in REMEDIATION_SCHEMA: every session is asked to return a
machine-readable verdict. That is what lets a downstream system branch on the
result instead of a human reading a transcript.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .config import settings

log = logging.getLogger(__name__)

# JSON Schema (draft 7) that every remediation session must fill in before it
# finishes. Without this we would only get prose back and the pipeline could
# not distinguish "fixed it" from "looked at it and gave up".
REMEDIATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "outcome": {
            "type": "string",
            "enum": ["fixed", "no_change_needed", "blocked", "failed"],
            "description": (
                "fixed = a PR was opened with a real change. "
                "no_change_needed = investigated and the issue is invalid or "
                "already resolved. blocked = needs a human decision. "
                "failed = attempted but could not complete."
            ),
        },
        "pr_url": {
            "type": "string",
            "description": "URL of the pull request opened, or empty string if none.",
        },
        "summary": {
            "type": "string",
            "description": "Two or three sentences on what changed and why.",
        },
        "files_changed": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Repo-relative paths modified.",
        },
        "verification": {
            "type": "string",
            "description": (
                "What was actually run to verify the change (test command and "
                "its result). State plainly if verification was not possible."
            ),
        },
        "confidence": {
            "type": "string",
            "enum": ["high", "medium", "low"],
            "description": "Confidence that this change is correct and safe to merge.",
        },
        "human_review_notes": {
            "type": "string",
            "description": "Anything a reviewer must check before merging.",
        },
    },
    "required": ["outcome", "summary", "confidence"],
}


class DevinError(RuntimeError):
    pass


class DevinClient:
    def __init__(self, api_key: str | None = None, base_url: str | None = None):
        self.api_key = api_key or settings.devin_api_key
        self.base_url = (base_url or settings.devin_base_url).rstrip("/")
        self._client = httpx.Client(timeout=60.0)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }

    def create_session(
        self,
        prompt: str,
        *,
        title: str | None = None,
        tags: list[str] | None = None,
        max_acu_limit: int | None = None,
        idempotent: bool = True,
        output_schema: dict | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "prompt": prompt,
            "idempotent": idempotent,
            "structured_output_schema": output_schema or REMEDIATION_SCHEMA,
        }
        if title:
            body["title"] = title[:200]
        if tags:
            body["tags"] = tags[:50]
        limit = max_acu_limit if max_acu_limit is not None else settings.devin_max_acu
        if limit:
            body["max_acu_limit"] = limit

        resp = self._client.post(
            f"{self.base_url}/sessions", json=body, headers=self._headers()
        )
        if resp.status_code >= 400:
            raise DevinError(
                f"create_session failed: {resp.status_code} {resp.text[:500]}"
            )
        return resp.json()

    def get_session(self, session_id: str) -> dict[str, Any]:
        resp = self._client.get(
            f"{self.base_url}/sessions/{session_id}", headers=self._headers()
        )
        if resp.status_code >= 400:
            raise DevinError(
                f"get_session({session_id}) failed: "
                f"{resp.status_code} {resp.text[:500]}"
            )
        return resp.json()

    def send_message(self, session_id: str, message: str) -> None:
        resp = self._client.post(
            f"{self.base_url}/session/{session_id}/message",
            json={"message": message},
            headers=self._headers(),
        )
        if resp.status_code >= 400:
            raise DevinError(
                f"send_message({session_id}) failed: "
                f"{resp.status_code} {resp.text[:500]}"
            )

    def list_sessions(self, limit: int = 50) -> list[dict[str, Any]]:
        resp = self._client.get(
            f"{self.base_url}/sessions",
            params={"limit": limit},
            headers=self._headers(),
        )
        resp.raise_for_status()
        return resp.json().get("sessions", [])

    def close(self) -> None:
        self._client.close()


def classify(session: dict[str, Any]) -> tuple[str, str | None]:
    """Map a Devin session payload onto our own status vocabulary.

    Returns (status, failure_reason). Devin's status_enum tells us whether the
    session is still alive; the structured output tells us whether it actually
    succeeded. Both matter -- a session can finish cleanly having achieved
    nothing, and that must not be counted as a success.
    """
    status_enum = (session.get("status_enum") or session.get("status") or "").lower()
    structured = session.get("structured_output") or {}
    outcome = (structured.get("outcome") or "").lower()

    # The verdict outranks the session's liveness state.
    #
    # Devin routinely finishes the work -- opens the PR, fills in the schema --
    # and then parks the session in `blocked`, idle and awaiting further
    # instruction. Reading `status_enum` first therefore reports a completed
    # remediation as "needs a human decision", which is the single most
    # damaging thing this classifier could get wrong: it under-reports real
    # delivered value and sends reviewers chasing work that is already done.
    # Structured output is only ever emitted once Devin has reached a verdict,
    # so if it is present, it is authoritative.
    if outcome:
        if outcome in {"fixed", "no_change_needed"}:
            return "succeeded", None
        if outcome == "blocked":
            return "failed", "Devin reported it was blocked: needs a human decision"
        if outcome == "failed":
            return "failed", structured.get("summary") or "Devin reported failure"

    if status_enum in {
        "working", "resumed", "resume_requested", "resume_requested_frontend",
        "suspend_requested", "suspend_requested_frontend",
    }:
        return "running", None
    if status_enum == "blocked":
        # Blocked with no verdict yet: genuinely waiting on a human.
        return "blocked", "Devin is blocked and awaiting input"
    if status_enum == "expired":
        return "timed_out", "Session expired before reaching a terminal outcome"
    if status_enum == "finished":
        # Finished without filling in the schema -- treat as a failure so it
        # shows up in the dashboard instead of vanishing.
        return "failed", "Session finished without returning structured output"

    return "running", None
