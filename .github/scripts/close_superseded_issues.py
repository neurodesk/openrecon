#!/usr/bin/env python3
"""Close superseded OpenRecon/FIRE container test issues after a new build issue opens.

Safety guards (all fail closed):
1. Matches the exact (vendor, name) pair parsed from the OpenRecon image name so
   prefix-similar apps (e.g. spinalcordtoolbox vs spinalcordtoolboxlite) never collide.
2. Closes only strictly lower-numbered open issues (issue.number < new_issue_number).
3. Never closes an issue that has any assignee or any comment (human or bot).
4. Verifies that the new replacement issue exists, is open, and matches the same
   exact (vendor, name) identity before closing anything, and re-verifies each
   candidate issue immediately prior to closing in --apply mode.
5. Posts ``Superseded by #<new_issue_number>`` when closing each superseded issue.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Dict, List, Optional, Sequence, Tuple

REPO_RE = re.compile(r"^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$")
VERSION_RE = r"[0-9]+(?:\.[0-9]+)+(?:[.-](?:post|build|rc|dev|alpha|beta)[0-9]+)?"
OPENRECON_IMAGE_RE = re.compile(
    rf"^OpenRecon_(?P<vendor>[^/\s_]+)_(?P<name>[^/\s]+?)_V(?P<version>{VERSION_RE})$"
)
ISSUE_TITLE_RE = re.compile(
    r"^New container (?P<openrecon_image>OpenRecon_[^\s/]+)(?: / (?P<fire_image>FIRE_[^\s/]+))?$"
)
ISSUE_URL_RE = re.compile(
    r"^https://[^/\s]+/(?P<repo>[A-Za-z0-9._-]+/[A-Za-z0-9._-]+)/issues/(?P<number>[1-9][0-9]*)/?$"
)


@dataclass(frozen=True)
class ContainerIdentity:
    vendor: str
    name: str

    @property
    def title_prefix(self) -> str:
        return f"New container OpenRecon_{self.vendor}_{self.name}_V"


@dataclass(frozen=True)
class ParsedImageName:
    raw: str
    identity: ContainerIdentity
    version: str


@dataclass(frozen=True)
class IssueSummary:
    number: int
    title: str
    state: str
    comment_count: int
    assignees: Tuple[str, ...]
    is_pull_request: bool = False


@dataclass(frozen=True)
class SkippedIssue:
    number: int
    title: str
    reason: str


@dataclass(frozen=True)
class ClosePlan:
    target_identity: ContainerIdentity
    new_issue_number: int
    to_close: Tuple[IssueSummary, ...]
    skipped: Tuple[SkippedIssue, ...]


def validate_repo(repo: str) -> str:
    cleaned = repo.strip()
    if not REPO_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid GitHub repository slug: {repo!r}")
    return cleaned


def parse_openrecon_image_name(image_name: str) -> Optional[ParsedImageName]:
    """Parse ``OpenRecon_<vendor>_<name>_V<version>`` into its exact identity."""
    if not isinstance(image_name, str):
        return None
    match = OPENRECON_IMAGE_RE.fullmatch(image_name)
    if match is None:
        return None
    return ParsedImageName(
        raw=image_name,
        identity=ContainerIdentity(
            vendor=match.group("vendor"),
            name=match.group("name"),
        ),
        version=match.group("version"),
    )


def parse_container_issue_title(title: str) -> Optional[ParsedImageName]:
    """Parse a build-generated container issue title into its exact OpenRecon identity."""
    if not isinstance(title, str):
        return None
    match = ISSUE_TITLE_RE.fullmatch(title)
    if match is None:
        return None
    return parse_openrecon_image_name(match.group("openrecon_image"))


def parse_issue_url(url: str, expected_repo: Optional[str] = None) -> int:
    """Extract the issue number from a GitHub issue URL, verifying repository match."""
    cleaned = url.strip()
    match = ISSUE_URL_RE.fullmatch(cleaned)
    if match is None:
        raise ValueError(f"Invalid GitHub issue URL: {url!r}")
    repo = match.group("repo")
    if expected_repo is not None and repo.lower() != expected_repo.lower():
        raise ValueError(
            f"Issue URL repository {repo!r} does not match expected repository {expected_repo!r}"
        )
    return int(match.group("number"))


def parse_issue_url_file(path: Path, expected_repo: Optional[str] = None) -> int:
    """Read the created issue URL from the last non-empty line of ``path``."""
    if not path.is_file():
        raise ValueError(f"New issue URL file does not exist: {path}")
    lines = [
        line.strip()
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not lines:
        raise ValueError(f"New issue URL file is empty: {path}")
    return parse_issue_url(lines[-1], expected_repo=expected_repo)


def parse_github_issue_payload(raw: object) -> IssueSummary:
    """Strictly parse a GitHub REST issue object, failing closed on missing metadata."""
    if not isinstance(raw, dict):
        raise ValueError(f"Expected issue JSON object, got {type(raw).__name__}")

    number = raw.get("number")
    if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
        raise ValueError(f"Invalid issue number in GitHub payload: {number!r}")

    title = raw.get("title")
    if not isinstance(title, str):
        raise ValueError(f"Invalid title for issue #{number}: {title!r}")

    state = raw.get("state")
    if not isinstance(state, str) or not state.strip():
        raise ValueError(f"Invalid state for issue #{number}: {state!r}")

    raw_comments = raw.get("comments")
    if isinstance(raw_comments, bool):
        raise ValueError(f"Invalid comments field for issue #{number}: {raw_comments!r}")
    if isinstance(raw_comments, int) and raw_comments >= 0:
        comment_count = raw_comments
    elif isinstance(raw_comments, list):
        comment_count = len(raw_comments)
    else:
        raise ValueError(
            f"Missing or invalid comments count for issue #{number}: {raw_comments!r}"
        )

    raw_assignees = raw.get("assignees")
    if not isinstance(raw_assignees, list):
        raise ValueError(
            f"Missing or invalid assignees list for issue #{number}: {raw_assignees!r}"
        )

    assignees: List[str] = []
    for entry in raw_assignees:
        if isinstance(entry, dict) and isinstance(entry.get("login"), str) and entry["login"]:
            assignees.append(entry["login"])
        elif isinstance(entry, str) and entry:
            assignees.append(entry)
        else:
            assignees.append("<unknown>")

    singular_assignee = raw.get("assignee")
    if singular_assignee is not None:
        if isinstance(singular_assignee, dict) and isinstance(
            singular_assignee.get("login"), str
        ):
            login = singular_assignee["login"] or "<unknown>"
        elif isinstance(singular_assignee, str) and singular_assignee:
            login = singular_assignee
        else:
            login = "<unknown>"
        if login not in assignees:
            assignees.append(login)

    is_pull_request = raw.get("pull_request") is not None

    return IssueSummary(
        number=number,
        title=title,
        state=state.strip(),
        comment_count=comment_count,
        assignees=tuple(assignees),
        is_pull_request=is_pull_request,
    )


def evaluate_issue_for_closure(
    issue: IssueSummary,
    target_identity: ContainerIdentity,
    new_issue_number: int,
) -> Tuple[bool, Optional[str]]:
    """Return ``(should_close, skip_reason)`` for a single issue.

    Returns ``(False, None)`` for non-matching/closed/PR items that are out of scope,
    ``(False, reason)`` for matching open issues blocked by a safety guard, and
    ``(True, None)`` only when all safety guards pass.
    """
    if issue.is_pull_request:
        return False, None
    if issue.state.upper() != "OPEN":
        return False, None

    parsed_title = parse_container_issue_title(issue.title)
    if parsed_title is None or parsed_title.identity != target_identity:
        return False, None

    if issue.number == new_issue_number:
        return False, "is the newly created replacement issue"
    if issue.number > new_issue_number:
        return (
            False,
            f"issue number #{issue.number} is greater than replacement issue #{new_issue_number}",
        )
    if issue.assignees:
        return False, f"has assignee(s): {', '.join(issue.assignees)}"
    if issue.comment_count > 0:
        return False, f"has {issue.comment_count} comment(s)"
    return True, None


def plan_superseded_closures(
    target_image_name: str,
    new_issue_number: int,
    issues: Sequence[IssueSummary],
) -> ClosePlan:
    """Compute which open issues are safe to close as superseded."""
    if (
        isinstance(new_issue_number, bool)
        or not isinstance(new_issue_number, int)
        or new_issue_number <= 0
    ):
        raise ValueError(f"Invalid replacement issue number: {new_issue_number!r}")

    parsed_target = parse_openrecon_image_name(target_image_name)
    if parsed_target is None:
        raise ValueError(
            f"Invalid OpenRecon image name (expected OpenRecon_<vendor>_<name>_V<version>): "
            f"{target_image_name!r}"
        )

    # Deduplicate by issue number conservatively: if the same issue appears more than once,
    # retain the stricter comment/assignee counts so pagination overlap can never weaken a guard.
    deduped: Dict[int, IssueSummary] = {}
    for issue in issues:
        existing = deduped.get(issue.number)
        if existing is None:
            deduped[issue.number] = issue
        else:
            merged_assignees = tuple(dict.fromkeys(existing.assignees + issue.assignees))
            deduped[issue.number] = IssueSummary(
                number=issue.number,
                title=issue.title,
                state=issue.state if existing.state.upper() == "OPEN" else existing.state,
                comment_count=max(existing.comment_count, issue.comment_count),
                assignees=merged_assignees,
                is_pull_request=existing.is_pull_request or issue.is_pull_request,
            )

    to_close: List[IssueSummary] = []
    skipped: List[SkippedIssue] = []
    for number in sorted(deduped):
        issue = deduped[number]
        should_close, reason = evaluate_issue_for_closure(
            issue,
            target_identity=parsed_target.identity,
            new_issue_number=new_issue_number,
        )
        if should_close:
            to_close.append(issue)
        elif reason is not None:
            skipped.append(SkippedIssue(number=issue.number, title=issue.title, reason=reason))

    return ClosePlan(
        target_identity=parsed_target.identity,
        new_issue_number=new_issue_number,
        to_close=tuple(to_close),
        skipped=tuple(skipped),
    )


def _run_gh(cmd: Sequence[str]) -> str:
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise RuntimeError(f"GitHub CLI command failed ({' '.join(cmd)}): {stderr}")
    return result.stdout


def fetch_issue(repo: str, issue_number: int) -> IssueSummary:
    raw = _run_gh(["gh", "api", f"repos/{repo}/issues/{issue_number}"])
    payload = json.loads(raw)
    return parse_github_issue_payload(payload)


def verify_replacement_issue(
    repo: str,
    new_issue_number: int,
    target_identity: ContainerIdentity,
) -> IssueSummary:
    """Confirm the replacement issue exists, is open, and matches the target app."""
    issue = fetch_issue(repo, new_issue_number)
    if issue.is_pull_request:
        raise RuntimeError(
            f"Replacement #{new_issue_number} in {repo} is a pull request, not an issue."
        )
    if issue.state.upper() != "OPEN":
        raise RuntimeError(
            f"Replacement issue #{new_issue_number} in {repo} is not open (state={issue.state!r})."
        )
    parsed = parse_container_issue_title(issue.title)
    if parsed is None or parsed.identity != target_identity:
        raise RuntimeError(
            f"Replacement issue #{new_issue_number} title {issue.title!r} does not match "
            f"target identity {target_identity.vendor}/{target_identity.name}."
        )
    return issue


def list_open_issues(
    repo: str,
    per_page: int = 100,
    max_pages: int = 100,
) -> List[IssueSummary]:
    """Fetch all open issues for ``repo`` using explicit pagination."""
    issues_by_number: Dict[int, IssueSummary] = {}
    for page in range(1, max_pages + 1):
        endpoint = f"repos/{repo}/issues?state=open&per_page={per_page}&page={page}"
        raw = _run_gh(["gh", "api", endpoint])
        payload = json.loads(raw) if raw.strip() else []
        if not isinstance(payload, list):
            raise RuntimeError(
                f"Expected JSON array from GitHub API ({endpoint}), got {type(payload).__name__}"
            )
        for item in payload:
            issue = parse_github_issue_payload(item)
            if issue.is_pull_request:
                continue
            existing = issues_by_number.get(issue.number)
            if existing is None:
                issues_by_number[issue.number] = issue
            else:
                merged_assignees = tuple(dict.fromkeys(existing.assignees + issue.assignees))
                issues_by_number[issue.number] = IssueSummary(
                    number=issue.number,
                    title=issue.title,
                    state=issue.state,
                    comment_count=max(existing.comment_count, issue.comment_count),
                    assignees=merged_assignees,
                    is_pull_request=False,
                )
        if len(payload) < per_page:
            return [issues_by_number[num] for num in sorted(issues_by_number)]
    raise RuntimeError(
        f"Exceeded max pagination limit ({max_pages} pages of {per_page}) listing open issues "
        f"in {repo}; refusing to close issues based on an incomplete listing."
    )


def format_superseded_comment(new_issue_number: int) -> str:
    return f"Superseded by #{new_issue_number}"


def close_issue(repo: str, issue_number: int, new_issue_number: int) -> None:
    comment = format_superseded_comment(new_issue_number)
    _run_gh(
        [
            "gh",
            "issue",
            "close",
            str(issue_number),
            "--repo",
            repo,
            "--reason",
            "not planned",
            "--comment",
            comment,
        ]
    )


def execute_plan(
    repo: str,
    plan: ClosePlan,
    apply: bool,
    reverify_before_close: bool = True,
) -> Tuple[List[int], List[SkippedIssue]]:
    """Execute (or preview) a closure plan, optionally re-verifying each issue before closing."""
    mode = "APPLY" if apply else "DRY-RUN"
    print(
        f"=== Superseded container issue cleanup ({mode}) on {repo} "
        f"[{plan.target_identity.vendor}/{plan.target_identity.name}, "
        f"replacement #{plan.new_issue_number}] ==="
    )

    skipped_all: List[SkippedIssue] = list(plan.skipped)
    for skipped in plan.skipped:
        print(f"  skipped #{skipped.number} ({skipped.title}): {skipped.reason}")

    closed_numbers: List[int] = []
    comment = format_superseded_comment(plan.new_issue_number)
    for issue in plan.to_close:
        if not apply:
            print(f"  would close #{issue.number} ({issue.title}): {comment}")
            continue

        if reverify_before_close:
            fresh = fetch_issue(repo, issue.number)
            should_close, reason = evaluate_issue_for_closure(
                fresh,
                target_identity=plan.target_identity,
                new_issue_number=plan.new_issue_number,
            )
            if not should_close:
                skip_reason = reason or f"no longer eligible (state={fresh.state!r})"
                skipped_entry = SkippedIssue(
                    number=fresh.number,
                    title=fresh.title,
                    reason=f"re-verification: {skip_reason}",
                )
                skipped_all.append(skipped_entry)
                print(
                    f"  skipped #{skipped_entry.number} ({skipped_entry.title}): "
                    f"{skipped_entry.reason}"
                )
                continue

        close_issue(repo, issue.number, plan.new_issue_number)
        closed_numbers.append(issue.number)
        print(f"  closed #{issue.number} ({issue.title}): {comment}")

    if apply:
        print(
            f"Summary: closed {len(closed_numbers)} superseded issue(s); "
            f"skipped {len(skipped_all)} matching issue(s)."
        )
    else:
        print(
            f"Summary: would close {len(plan.to_close)} superseded issue(s); "
            f"skipped {len(skipped_all)} matching issue(s)."
        )
    return closed_numbers, skipped_all


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Close superseded open container test issues for the exact same "
            "OpenRecon (vendor, app) identity after a replacement issue is created."
        )
    )
    parser.add_argument(
        "--repo",
        required=True,
        help="Target GitHub repository in owner/name form (e.g. neurodesk/openrecon).",
    )
    parser.add_argument(
        "--image-name",
        required=True,
        help="Newly built OpenRecon image name (e.g. OpenRecon_neurodesk_qsmxt_V14.0.0).",
    )
    new_issue_group = parser.add_mutually_exclusive_group(required=True)
    new_issue_group.add_argument(
        "--new-issue-number",
        type=int,
        help="Issue number of the newly created replacement issue.",
    )
    new_issue_group.add_argument(
        "--new-issue-url",
        help="URL of the newly created replacement issue.",
    )
    new_issue_group.add_argument(
        "--new-issue-url-file",
        type=Path,
        help="File whose last non-empty line contains the URL of the newly created issue.",
    )
    exec_group = parser.add_mutually_exclusive_group()
    exec_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview which issues would be closed without modifying GitHub (default).",
    )
    exec_group.add_argument(
        "--apply",
        action="store_true",
        help="Actually comment on and close superseded issues.",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    try:
        repo = validate_repo(args.repo)
        image_name = args.image_name.strip()
        parsed_target = parse_openrecon_image_name(image_name)
        if parsed_target is None:
            raise ValueError(
                f"Invalid OpenRecon image name (expected OpenRecon_<vendor>_<name>_V<version>): "
                f"{args.image_name!r}"
            )

        if args.new_issue_number is not None:
            if args.new_issue_number <= 0:
                raise ValueError(
                    f"--new-issue-number must be positive, got {args.new_issue_number}"
                )
            new_issue_number = args.new_issue_number
        elif args.new_issue_url is not None:
            new_issue_number = parse_issue_url(args.new_issue_url, expected_repo=repo)
        else:
            new_issue_number = parse_issue_url_file(
                args.new_issue_url_file, expected_repo=repo
            )

        verify_replacement_issue(repo, new_issue_number, parsed_target.identity)
        open_issues = list_open_issues(repo)
        plan = plan_superseded_closures(image_name, new_issue_number, open_issues)
        execute_plan(repo, plan, apply=bool(args.apply))
    except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
