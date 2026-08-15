"""Minimal GitHub REST client.

Only the operations this pipeline needs: read labelled issues, comment, label,
and close. Kept small on purpose -- no SDK dependency to audit.
"""

from __future__ import annotations

import logging
from typing import Any

import httpx

from .config import settings

log = logging.getLogger(__name__)


class GitHubError(RuntimeError):
    pass


class GitHubClient:
    def __init__(self, token: str | None = None, repo: str | None = None):
        self.token = token or settings.github_token
        self.repo = repo or settings.github_repo
        self.api = settings.github_api.rstrip("/")
        self._client = httpx.Client(timeout=30.0)

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{self.api}{path}"
        resp = self._client.request(method, url, headers=self._headers(), **kwargs)
        if resp.status_code >= 400:
            raise GitHubError(f"{method} {path} -> {resp.status_code} {resp.text[:400]}")
        if resp.status_code == 204 or not resp.content:
            return None
        return resp.json()

    def get_file(self, path: str) -> dict[str, Any]:
        """Fetch a file's metadata + base64 content from the default branch."""
        return self._request("GET", f"/repos/{self.repo}/contents/{path}")

    # --- issues ---

    def create_issue(
        self, title: str, body: str, labels: list[str] | None = None
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/repos/{self.repo}/issues",
            json={"title": title, "body": body, "labels": labels or []},
        )

    def list_issues(self, labels: str | None = None, state: str = "open") -> list[dict]:
        params: dict[str, Any] = {"state": state, "per_page": 100}
        if labels:
            params["labels"] = labels
        issues = self._request("GET", f"/repos/{self.repo}/issues", params=params) or []
        # The issues endpoint also returns PRs; filter them out.
        return [i for i in issues if "pull_request" not in i]

    def get_issue(self, number: int) -> dict[str, Any]:
        return self._request("GET", f"/repos/{self.repo}/issues/{number}")

    def comment(self, number: int, body: str) -> dict[str, Any]:
        return self._request(
            "POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": body}
        )

    def add_labels(self, number: int, labels: list[str]) -> Any:
        return self._request(
            "POST",
            f"/repos/{self.repo}/issues/{number}/labels",
            json={"labels": labels},
        )

    def remove_label(self, number: int, label: str) -> None:
        try:
            self._request("DELETE", f"/repos/{self.repo}/issues/{number}/labels/{label}")
        except GitHubError as exc:
            # Removing a label that isn't there is not an error worth raising.
            if "404" not in str(exc):
                raise

    def ensure_label(self, name: str, color: str, description: str) -> None:
        try:
            self._request(
                "POST",
                f"/repos/{self.repo}/labels",
                json={"name": name, "color": color, "description": description},
            )
        except GitHubError as exc:
            if "422" not in str(exc):  # already exists
                raise

    def close(self) -> None:
        self._client.close()
