"""Scheduled trigger: dependency vulnerability scan -> GitHub issues.

Reads the pinned Python dependencies straight out of the target repo via the
GitHub API (so no checkout or mount is needed) and queries OSV.dev, the same
free vulnerability database `pip-audit` uses. Findings become labelled issues,
which the dispatcher then turns into Devin sessions.

This is the "event" in event-driven: a scheduled scan producing tickets, which
is how most real security programmes actually feed engineering work.
"""

from __future__ import annotations

import base64
import logging
import re
from typing import Any, Iterable

import httpx

from . import db
from .config import settings
from .github import GitHubClient, GitHubError

log = logging.getLogger(__name__)

OSV_BATCH_URL = "https://api.osv.dev/v1/querybatch"
OSV_VULN_URL = "https://api.osv.dev/v1/vulns/{vuln_id}"

# Manifests to scan, in the target repo.
PYTHON_MANIFESTS = ["requirements/base.txt", "requirements/development.txt"]

# Marker embedded in every issue this scanner files, so re-runs can recognise
# their own past output and never file the same CVE twice.
MARKER = "<!-- autofix-scanner:{key} -->"

PIN_RE = re.compile(r"^([A-Za-z0-9._-]+)\s*==\s*([A-Za-z0-9._-]+)")

SEVERITY_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3}


def parse_pins(text: str) -> dict[str, str]:
    """Extract `package==version` pins from a pip requirements file."""
    pins: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        line = line.split(";")[0].split("#")[0].strip()
        match = PIN_RE.match(line)
        if match:
            pins[match.group(1).lower()] = match.group(2)
    return pins


def fetch_manifest(gh: GitHubClient, path: str) -> str | None:
    try:
        data = gh.get_file(path)
    except GitHubError as exc:
        log.warning("could not fetch %s: %s", path, exc)
        return None
    if not isinstance(data, dict) or "content" not in data:
        return None
    return base64.b64decode(data["content"]).decode("utf-8", errors="replace")


def query_osv(pins: dict[str, str]) -> dict[str, list[str]]:
    """Return {package: [vuln_id, ...]} for packages with known advisories."""
    names = list(pins)
    findings: dict[str, list[str]] = {}
    with httpx.Client(timeout=60.0) as client:
        # OSV caps batch size; chunk to stay well inside it.
        for start in range(0, len(names), 100):
            chunk = names[start:start + 100]
            queries = [
                {"package": {"name": n, "ecosystem": "PyPI"}, "version": pins[n]}
                for n in chunk
            ]
            try:
                resp = client.post(OSV_BATCH_URL, json={"queries": queries})
                resp.raise_for_status()
            except httpx.HTTPError as exc:
                log.warning("OSV batch query failed: %s", exc)
                continue
            for name, result in zip(chunk, resp.json().get("results", [])):
                vulns = result.get("vulns") or []
                if vulns:
                    findings[name] = [v["id"] for v in vulns]
    return findings


def fetch_vuln_detail(vuln_id: str) -> dict[str, Any]:
    try:
        with httpx.Client(timeout=30.0) as client:
            resp = client.get(OSV_VULN_URL.format(vuln_id=vuln_id))
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPError as exc:
        log.warning("could not fetch OSV detail for %s: %s", vuln_id, exc)
        return {}


def severity_of(detail: dict[str, Any]) -> str:
    """Best-effort severity from OSV's inconsistent severity fields."""
    db_specific = detail.get("database_specific") or {}
    raw = str(db_specific.get("severity", "")).lower()
    if raw in SEVERITY_ORDER:
        return raw
    for sev in detail.get("severity", []) or []:
        score = str(sev.get("score", ""))
        # CVSS v3 vector strings do not carry a rating, but many entries put a
        # numeric base score here instead.
        try:
            value = float(score)
        except ValueError:
            continue
        if value >= 9.0:
            return "critical"
        if value >= 7.0:
            return "high"
        if value >= 4.0:
            return "medium"
        return "low"
    return "medium"


def fixed_versions(detail: dict[str, Any], package: str) -> list[str]:
    fixes: list[str] = []
    for affected in detail.get("affected", []) or []:
        pkg = (affected.get("package") or {}).get("name", "").lower()
        if pkg != package.lower():
            continue
        for rng in affected.get("ranges", []) or []:
            for event in rng.get("events", []) or []:
                if "fixed" in event:
                    fixes.append(event["fixed"])
    # Preserve order, drop duplicates.
    return list(dict.fromkeys(fixes))


def build_issue(package: str, version: str, vuln_ids: list[str],
                details: list[dict], manifest: str) -> tuple[str, str, str]:
    """Return (title, body, severity) for one vulnerable package."""
    severities = [severity_of(d) for d in details if d]
    severity = min(severities, key=lambda s: SEVERITY_ORDER.get(s, 9), default="medium")

    all_fixes: list[str] = []
    for detail in details:
        all_fixes.extend(fixed_versions(detail, package))
    all_fixes = list(dict.fromkeys(all_fixes))

    title = f"[security] {package} {version} has {len(vuln_ids)} known " \
            f"{'advisory' if len(vuln_ids) == 1 else 'advisories'} ({severity})"

    lines = [
        MARKER.format(key=f"{package}@{version}"),
        f"Automated dependency scan (OSV.dev) flagged **`{package}=={version}`**, "
        f"pinned in `{manifest}`.",
        "",
        f"**Severity:** {severity}",
        "",
        "### Advisories",
        "",
    ]
    for detail in details:
        if not detail:
            continue
        vid = detail.get("id", "unknown")
        summary = detail.get("summary") or (detail.get("details") or "")[:220]
        aliases = ", ".join(detail.get("aliases", [])[:4])
        lines.append(f"- **[{vid}](https://osv.dev/vulnerability/{vid})**"
                     f"{f' ({aliases})' if aliases else ''} — {summary}")
    lines.append("")

    if all_fixes:
        lines += [
            "### Fixed versions reported upstream",
            "",
            ", ".join(f"`{v}`" for v in all_fixes[:10]),
            "",
        ]
    else:
        lines += [
            "> No fixed version is listed upstream. If no upgrade path exists, "
            "assess reachability and document the decision rather than forcing "
            "a bump.",
            "",
        ]

    lines += [
        "### Requested remediation",
        "",
        f"1. Confirm the vulnerable code path is actually reachable from Superset.",
        f"2. If it is, bump `{package}` to the **lowest** version that clears the "
        "advisories and regenerate any affected lockfiles.",
        "3. Check the upstream changelog for breaking changes and fix call sites.",
        "4. Verify with a targeted test run and report exactly what was run.",
        "",
        "_Filed automatically by the autonomous remediation pipeline._",
    ]
    return title, "\n".join(lines), severity


def existing_scanner_keys(gh: GitHubClient) -> set[str]:
    """Keys this scanner has already filed, from open and closed issues."""
    keys: set[str] = set()
    for state in ("open", "closed"):
        try:
            issues = gh.list_issues(labels="automated-scan", state=state)
        except GitHubError as exc:
            log.warning("could not list %s issues: %s", state, exc)
            continue
        for issue in issues:
            found = re.findall(r"<!-- autofix-scanner:(.+?) -->", issue.get("body") or "")
            keys.update(found)
    return keys


def ensure_labels(gh: GitHubClient) -> None:
    for name, color, desc in [
        (settings.trigger_label, "0e8a16", "Opt this issue into autonomous remediation"),
        ("automated-scan", "c5def5", "Filed by the automated dependency scanner"),
        ("security", "b60205", "Security finding"),
        ("dependencies", "0366d6", "Dependency change"),
        ("critical", "b60205", "Critical severity"),
        ("high", "d93f0b", "High severity"),
        ("medium", "fbca04", "Medium severity"),
        ("low", "c2e0c6", "Low severity"),
        ("devin-in-progress", "1d76db", "Devin session running"),
        ("devin-fixed", "0e8a16", "Devin opened a PR"),
        ("devin-failed", "b60205", "Devin could not complete"),
        ("devin-blocked", "5319e7", "Devin needs a human decision"),
    ]:
        try:
            gh.ensure_label(name, color, desc)
        except GitHubError as exc:
            log.warning("could not ensure label %s: %s", name, exc)


def run_scan(max_issues: int = 5, auto_label: bool = True) -> dict[str, Any]:
    """Scan, then file issues for anything new.

    `max_issues` is a deliberate throttle: the first scan of a repo the size of
    Superset can surface a lot, and filing dozens of issues that each spawn a
    paid agent session is not a good first impression. Highest severity first.
    """
    gh = GitHubClient()
    result: dict[str, Any] = {"scanned": 0, "vulnerable": 0, "filed": [], "skipped": 0}
    try:
        ensure_labels(gh)

        pins: dict[str, str] = {}
        source_of: dict[str, str] = {}
        for manifest in PYTHON_MANIFESTS:
            text = fetch_manifest(gh, manifest)
            if not text:
                continue
            for name, version in parse_pins(text).items():
                pins.setdefault(name, version)
                source_of.setdefault(name, manifest)

        result["scanned"] = len(pins)
        if not pins:
            log.warning("no pinned dependencies found; nothing to scan")
            return result

        log.info("scanning %s pinned packages against OSV", len(pins))
        findings = query_osv(pins)
        result["vulnerable"] = len(findings)
        log.info("%s package(s) have advisories", len(findings))

        already = existing_scanner_keys(gh)

        candidates = []
        for package, vuln_ids in findings.items():
            key = f"{package}@{pins[package]}"
            if key in already:
                result["skipped"] += 1
                continue
            details = [fetch_vuln_detail(v) for v in vuln_ids[:5]]
            title, body, severity = build_issue(
                package, pins[package], vuln_ids, details, source_of[package]
            )
            candidates.append((severity, package, title, body))

        candidates.sort(key=lambda c: SEVERITY_ORDER.get(c[0], 9))

        for severity, package, title, body in candidates[:max_issues]:
            labels = ["automated-scan", "security", "dependencies", severity]
            if auto_label:
                labels.append(settings.trigger_label)
            try:
                issue = gh.create_issue(title, body, labels)
            except GitHubError as exc:
                log.warning("could not file issue for %s: %s", package, exc)
                continue
            log.info("filed issue #%s for %s (%s)", issue["number"], package, severity)
            db.log_event(None, "scanner_filed_issue", {
                "issue": issue["number"], "package": package, "severity": severity,
            })
            result["filed"].append({
                "number": issue["number"],
                "package": package,
                "severity": severity,
                "url": issue["html_url"],
            })
    finally:
        gh.close()

    db.log_event(None, "scan_complete", result)
    return result
