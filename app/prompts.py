"""Prompt construction.

The prompt is the contract between this pipeline and the agent, so it is
treated as a first-class artifact rather than an f-string buried in a handler.

Three things every prompt must do:
  1. Scope the work narrowly. An unscoped agent on a repo the size of Superset
     will wander; a scoped one opens a reviewable PR.
  2. State the definition of done, including verification.
  3. Give an explicit escape hatch. "Open a PR no matter what" produces
     confident garbage; "stop and report blocked" produces a triage signal.
"""

from __future__ import annotations

REPO_CONVENTIONS = """\
Repository conventions you must follow:
- Conventional Commit messages, e.g. `fix(deps): bump x from 1.0 to 1.1`.
- Python is formatted and linted with `pre-commit`; run `pre-commit run --files <changed files>`
  and fix what it reports before opening the PR.
- Do not reformat, restructure, or "tidy" files you were not asked to change.
  A diff that touches unrelated lines will be rejected by review.
- Do not upgrade transitive dependencies beyond what the fix requires.
"""

GUARDRAILS = """\
Hard constraints:
- Open exactly one pull request, against branch `master` of the fork, from a new
  branch named `devin/issue-{issue_number}`.
- Keep the diff as small as the fix allows.
- Do NOT modify CI workflow files, release tooling, or secrets.
- Do NOT close the issue yourself; a human decides that.
- If you cannot verify the change, say so plainly in `verification` rather than
  implying you ran something you did not.
- If the task is ambiguous, under-specified, or would require a judgement call a
  maintainer should make, STOP. Do not guess. Set `outcome` to "blocked" and
  explain what decision is needed. A clean "blocked" is a good outcome; a
  plausible-looking wrong patch is the worst outcome.
"""


def build_remediation_prompt(
    *,
    repo: str,
    issue_number: int,
    issue_title: str,
    issue_body: str,
    category: str,
) -> str:
    """Assemble the full session prompt for one issue."""
    category_guidance = CATEGORY_GUIDANCE.get(category, CATEGORY_GUIDANCE["default"])

    return f"""\
You are remediating a single tracked issue in the repository `{repo}`.

## The issue

GitHub issue #{issue_number}: {issue_title}
Link: https://github.com/{repo}/issues/{issue_number}

{issue_body.strip() or "(no description provided)"}

## What to do

{category_guidance}

## Definition of done

1. A branch `devin/issue-{issue_number}` pushed to `{repo}`.
2. A pull request opened against `master` whose description:
   - opens with `Fixes #{issue_number}`,
   - explains what changed and why in two or three sentences,
   - states exactly what you ran to verify it and what the result was.
3. The structured output fully filled in, including an honest `confidence` and
   any `human_review_notes` a reviewer needs.

{REPO_CONVENTIONS}
{GUARDRAILS}

Work autonomously. Do not ask for confirmation -- if you need a decision that
only a maintainer can make, record it as `blocked` in the structured output and
finish.
"""


CATEGORY_GUIDANCE = {
    "dependency": """\
This is a dependency issue (an outdated or vulnerable package).

- Locate every manifest and lockfile that pins the package. In this repo that
  may include `requirements/*.in`, `requirements/*.txt`, `pyproject.toml`, and
  `superset-frontend/package.json` / `package-lock.json`.
- Bump to the minimum version that resolves the problem -- not the newest
  available. A minimal bump is far more likely to be merged.
- Regenerate lockfiles with the repo's own tooling rather than editing pinned
  hashes by hand.
- Read the upstream changelog between the old and new version. If there is a
  breaking change that affects how this repo uses the package, fix the call
  sites too, and call it out in `human_review_notes`.
- Verify: install the updated requirements and run the narrowest relevant test
  selection you can (the whole Superset suite is too slow -- do not attempt it).
""",
    "security": """\
This is a security finding.

- Confirm the vulnerability is genuinely reachable in this codebase before
  changing anything. If the vulnerable code path is not actually used here, that
  is a legitimate `no_change_needed` outcome -- say so and explain why.
- Prefer the smallest change that closes the hole. Do not refactor around it.
- Add or extend a test that fails without your fix and passes with it, unless
  the fix is a pure version bump.
- Never weaken an existing security control to make a test pass.
- In `human_review_notes`, state explicitly what an attacker could have done
  before the fix, so a reviewer can judge severity independently.
""",
    "code_quality": """\
This is a code quality / maintainability issue.

- Make the change surgically. Do not opportunistically fix nearby code.
- Behaviour must not change. If you find yourself changing behaviour, that is a
  sign the issue is under-specified -- stop and report `blocked`.
- Run the existing tests that cover the touched module and report the result.
""",
    "default": """\
Investigate the issue, determine the correct minimal fix, and implement it.
If the issue turns out to be invalid or already fixed, report `no_change_needed`
with your reasoning rather than inventing a change.
""",
}


def build_triage_prompt(*, repo: str, issue_number: int, issue_title: str,
                        issue_body: str) -> str:
    """A cheaper session that only classifies an issue, without fixing it.

    Used when an issue arrives with no category label, so the pipeline can route
    it correctly (or decide it is not worth an autonomous attempt at all).
    """
    return f"""\
Triage GitHub issue #{issue_number} in `{repo}`. Do NOT fix anything and do NOT
open a pull request. Read the issue and enough of the codebase to judge it.

Issue title: {issue_title}

{issue_body.strip() or "(no description provided)"}

Decide:
- `category`: one of dependency, security, code_quality, other.
- `severity`: one of critical, high, medium, low.
- `autofix_suitable`: true only if a competent agent could fix this
  autonomously with a small, reviewable diff and verify it. Anything needing a
  product decision, a schema migration, or broad refactoring is not suitable.
- `reasoning`: two sentences.
"""


TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "category": {
            "type": "string",
            "enum": ["dependency", "security", "code_quality", "other"],
        },
        "severity": {
            "type": "string",
            "enum": ["critical", "high", "medium", "low"],
        },
        "autofix_suitable": {"type": "boolean"},
        "reasoning": {"type": "string"},
    },
    "required": ["category", "severity", "autofix_suitable", "reasoning"],
}
