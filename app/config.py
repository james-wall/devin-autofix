"""Central configuration, loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

try:
    from dotenv import load_dotenv

    # Load .env when running outside Docker; in Docker, env_file already did it.
    load_dotenv(override=False)
except ImportError:  # pragma: no cover - dotenv is optional at runtime
    pass


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    raw = _env(name)
    return int(raw) if raw else default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = _env(name).lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass
class Settings:
    # --- Devin ---
    devin_api_key: str = field(default_factory=lambda: _env("DEVIN_API_KEY"))
    devin_base_url: str = field(
        default_factory=lambda: _env("DEVIN_BASE_URL", "https://api.devin.ai/v1")
    )
    # Hard ceiling on spend per session. The single most important guardrail
    # when you let an autonomous agent loose on a queue of issues.
    devin_max_acu: int = field(default_factory=lambda: _env_int("DEVIN_MAX_ACU", 10))
    # Refuse to have more than this many sessions in flight at once.
    max_concurrent_sessions: int = field(
        default_factory=lambda: _env_int("MAX_CONCURRENT_SESSIONS", 3)
    )
    # Sessions stuck in a non-terminal state longer than this are flagged.
    session_timeout_minutes: int = field(
        default_factory=lambda: _env_int("SESSION_TIMEOUT_MINUTES", 90)
    )

    # --- GitHub ---
    github_token: str = field(default_factory=lambda: _env("GITHUB_TOKEN"))
    github_repo: str = field(
        default_factory=lambda: _env("GITHUB_REPO", "james-wall/superset")
    )
    github_api: str = field(
        default_factory=lambda: _env("GITHUB_API", "https://api.github.com")
    )
    # Shared secret configured on the GitHub webhook; blank disables verification
    # (only acceptable for local simulation).
    webhook_secret: str = field(default_factory=lambda: _env("GITHUB_WEBHOOK_SECRET"))

    # The label that opts an issue into autonomous remediation. Nothing is
    # dispatched without it -- this is the human control point.
    trigger_label: str = field(
        default_factory=lambda: _env("TRIGGER_LABEL", "devin-fix")
    )

    # --- Runtime ---
    db_path: str = field(default_factory=lambda: _env("DB_PATH", "data/autofix.db"))
    reconcile_interval_seconds: int = field(
        default_factory=lambda: _env_int("RECONCILE_INTERVAL_SECONDS", 30)
    )
    # Fallback trigger: poll the GitHub issues API for labelled issues, for
    # environments where an inbound webhook cannot reach this service.
    poll_issues: bool = field(default_factory=lambda: _env_bool("POLL_ISSUES", True))
    poll_issues_interval_seconds: int = field(
        default_factory=lambda: _env_int("POLL_ISSUES_INTERVAL_SECONDS", 60)
    )
    # When true, no Devin session is created and no GitHub write happens; the
    # pipeline runs end to end against a fake. Used by the test suite.
    dry_run: bool = field(default_factory=lambda: _env_bool("DRY_RUN", False))

    @property
    def github_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.github_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    @property
    def devin_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.devin_api_key}",
            "Content-Type": "application/json",
        }

    def validate(self) -> list[str]:
        """Return a list of human-readable configuration problems."""
        problems = []
        if not self.dry_run:
            if not self.devin_api_key:
                problems.append("DEVIN_API_KEY is not set")
            if not self.github_token:
                problems.append("GITHUB_TOKEN is not set")
        if "/" not in self.github_repo:
            problems.append(f"GITHUB_REPO must be 'owner/name', got {self.github_repo!r}")
        return problems


settings = Settings()
