#!/usr/bin/env python3
"""Replay a GitHub `issues` webhook against a running pipeline.

GitHub cannot reach a laptop, so this reproduces the exact payload and signature
GitHub would send. It is the demo path and the integration-test path -- the
service cannot tell the difference between this and the real thing.

    python scripts/simulate_webhook.py --issue 12
    python scripts/simulate_webhook.py --issue 12 --url http://localhost:8000
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def build_payload(issue: dict, action: str = "labeled") -> dict:
    return {
        "action": action,
        "issue": issue,
        "repository": {"full_name": os.environ.get("GITHUB_REPO", "")},
        "sender": {"login": "simulate_webhook.py"},
    }


def sign(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def fetch_issue(number: int) -> dict:
    from app.github import GitHubClient

    gh = GitHubClient()
    try:
        return gh.get_issue(number)
    finally:
        gh.close()


def synthetic_issue(number: int, label: str) -> dict:
    return {
        "number": number,
        "title": "[security] example==1.0.0 has 1 known advisory (high)",
        "body": "Synthetic issue produced by simulate_webhook.py --offline.",
        "html_url": f"https://github.com/example/repo/issues/{number}",
        "labels": [{"name": label}, {"name": "security"}, {"name": "high"}],
    }


def main() -> int:
    from dotenv import load_dotenv

    load_dotenv()

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--issue", type=int, required=True, help="issue number")
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--action", default="labeled",
                        choices=["labeled", "opened", "reopened"])
    parser.add_argument("--offline", action="store_true",
                        help="use a synthetic issue instead of calling GitHub")
    args = parser.parse_args()

    label = os.environ.get("TRIGGER_LABEL", "devin-fix")

    if args.offline:
        issue = synthetic_issue(args.issue, label)
    else:
        try:
            issue = fetch_issue(args.issue)
        except Exception as exc:  # noqa: BLE001 - CLI surface
            print(f"could not fetch issue #{args.issue}: {exc}", file=sys.stderr)
            print("hint: pass --offline to use a synthetic payload", file=sys.stderr)
            return 1

    names = [lbl["name"] for lbl in issue.get("labels", [])]
    if label not in names:
        print(f"warning: issue #{args.issue} has no '{label}' label "
              f"(labels: {names or 'none'}) — the pipeline will ignore it.",
              file=sys.stderr)

    body = json.dumps(build_payload(issue, args.action)).encode()
    headers = {
        "Content-Type": "application/json",
        "X-GitHub-Event": "issues",
        "X-GitHub-Delivery": "simulated-delivery",
    }
    secret = os.environ.get("GITHUB_WEBHOOK_SECRET", "")
    if secret:
        headers["X-Hub-Signature-256"] = sign(body, secret)

    resp = httpx.post(f"{args.url.rstrip('/')}/webhook/github",
                      content=body, headers=headers, timeout=30.0)
    print(f"{resp.status_code} {resp.text}")
    return 0 if resp.status_code < 400 else 1


if __name__ == "__main__":
    raise SystemExit(main())
