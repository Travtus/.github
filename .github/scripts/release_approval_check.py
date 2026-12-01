"""Decide whether a pull request into a release branch is covered by peer review.

A release pull request promotes one stage branch into the next (develop -> qa -> uat -> main,
skipping stages a repository does not have). Its commits were reviewed in the pull requests
that brought them into the first stage, so it passes when every commit traces back to a merged
pull request with enough approvals. Any other pull request into the branch passes on its own
approvals. A release that fails the trace falls back to the same rule: approvals on the
release pull request itself.

An approval counts when it is the reviewer's latest decision, was made on the pull request's
final head commit, comes from a person other than the author, and, for a merged pull request,
was submitted before the merge.

The script only reads from the GitHub API. It writes a Markdown report to the job summary,
which is the change-management record for the merge.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

JsonDict = dict[str, Any]

STAGES = ("develop", "qa", "uat", "main")
# GitHub lists at most 250 commits of a pull request, and tracing costs about two API calls a
# commit against GITHUB_TOKEN's 1,000 an hour. Bigger releases need a person's approval.
MAX_TRACED_COMMITS = 249
HUMAN_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
DECISION_STATES = frozenset({"APPROVED", "CHANGES_REQUESTED", "DISMISSED"})


class Github(Protocol):
    """The read-only GitHub calls the check needs."""

    def pull(self, number: int) -> JsonDict: ...

    def pull_commits(self, number: int) -> list[JsonDict]: ...

    def commit_pulls(self, sha: str) -> list[JsonDict]: ...

    def pull_reviews(self, number: int) -> list[JsonDict]: ...

    def branches(self) -> list[str]: ...

    def branch_rules(self, branch: str) -> list[JsonDict]: ...


class GithubClient:
    """Minimal GitHub REST client using only the standard library."""

    def __init__(
        self, token: str, repository: str, api_url: str = "https://api.github.com"
    ) -> None:
        self.token = token
        self.repository = repository
        self.api_url = api_url.rstrip("/")

    def pull(self, number: int) -> JsonDict:
        return self._get(f"/pulls/{number}")[0]

    def pull_commits(self, number: int) -> list[JsonDict]:
        return self._paginate(f"/pulls/{number}/commits")

    def commit_pulls(self, sha: str) -> list[JsonDict]:
        return self._paginate(f"/commits/{sha}/pulls")

    def pull_reviews(self, number: int) -> list[JsonDict]:
        return self._paginate(f"/pulls/{number}/reviews")

    def branches(self) -> list[str]:
        return [branch["name"] for branch in self._paginate("/branches")]

    def branch_rules(self, branch: str) -> list[JsonDict]:
        return self._paginate(f"/rules/branches/{urllib.parse.quote(branch, safe='')}")

    def _paginate(self, path: str) -> list[JsonDict]:
        items: list[JsonDict] = []
        for page in self._pages(path):
            items.extend(page)
        return items

    def _pages(self, path: str) -> Iterable[Any]:
        url: str | None = f"{self.api_url}/repos/{self.repository}{path}?per_page=100"
        while url:
            body, url = self._get_url(url)
            yield body

    def _get(self, path: str) -> list[JsonDict]:
        body, _ = self._get_url(f"{self.api_url}/repos/{self.repository}{path}")
        return [body]

    def _get_url(self, url: str) -> tuple[Any, str | None]:
        request = urllib.request.Request(  # noqa: S310 - URL is built from the API base above.
            url,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310
            return json.load(response), _next_link(response.headers.get("Link", ""))


def _next_link(header: str) -> str | None:
    match = re.search(r'<([^>]+)>;\s*rel="next"', header)
    return match.group(1) if match else None


@dataclass
class Approval:
    login: str
    submitted_at: str
    commit_id: str


@dataclass
class PullReview:
    """Whether one pull request carries the approvals its base branch requires."""

    number: int
    url: str
    title: str
    author: str
    base: str
    head: str
    required: int
    approvals: list[Approval]
    problems: list[str]

    @property
    def approved(self) -> bool:
        return len(self.approvals) >= self.required


@dataclass
class CommitResult:
    sha: str
    url: str
    message: str
    status: str  # "approved", "skipped" or "failed"
    reason: str
    sources: list[PullReview] = field(default_factory=list)


@dataclass
class Report:
    repository: str
    pull: JsonDict
    previous_stage: str | None
    is_release: bool
    traced: bool
    commit_count: int
    mode: str
    passed: bool
    basis: str
    own_review: PullReview | None
    commits: list[CommitResult]
    checked_at: str
    run_url: str | None

    @property
    def failing(self) -> list[CommitResult]:
        return [commit for commit in self.commits if commit.status == "failed"]


def previous_stage(base: str, branches: Iterable[str]) -> str | None:
    """Return the nearest existing stage before ``base``, or None if base is not a later stage."""
    if base not in STAGES[1:]:
        return None
    existing = set(branches)
    for stage in reversed(STAGES[: STAGES.index(base)]):
        if stage in existing:
            return stage
    return None


def _head_repository(pull: JsonDict) -> str | None:
    repo = (pull.get("head") or {}).get("repo")
    return repo.get("full_name") if repo else None


def is_stage_promotion(pull: JsonDict, repository: str) -> bool:
    """Tell whether a pull request runs between two stage branches (release or back-merge)."""
    return (
        pull["head"]["ref"] in STAGES
        and pull["base"]["ref"] in STAGES
        and _head_repository(pull) == repository
    )


class ApprovalChecker:
    """Evaluates approvals with per-run caches, so each pull request is read once."""

    def __init__(self, github: Github, minimum_approvals: int = 1) -> None:
        self.github = github
        self.minimum_approvals = minimum_approvals
        self._rules: dict[str, int] = {}
        self._reviews: dict[int, PullReview] = {}

    def required_approvals(self, branch: str) -> int:
        """Return the configured minimum or the branch's ruleset requirement, if higher."""
        if branch not in self._rules:
            from_rules = [
                int(rule.get("parameters", {}).get("required_approving_review_count", 0))
                for rule in self.github.branch_rules(branch)
                if rule.get("type") == "pull_request"
            ]
            self._rules[branch] = max([self.minimum_approvals, *from_rules])
        return self._rules[branch]

    def review(self, pull: JsonDict, required: int | None = None) -> PullReview:
        number = int(pull["number"])
        if number in self._reviews:
            return self._reviews[number]
        author = pull["user"]["login"]
        head_sha = pull["head"]["sha"]
        merged_at = pull.get("merged_at")
        if required is None:
            required = self.required_approvals(pull["base"]["ref"])

        latest: dict[str, JsonDict] = {}
        for review in self.github.pull_reviews(number):
            user = review.get("user") or {}
            if review.get("state") in DECISION_STATES and user.get("login"):
                latest[user["login"]] = review  # reviews are returned oldest first

        approvals: list[Approval] = []
        problems: list[str] = []
        for login, review in latest.items():
            user = review["user"]
            if review["state"] != "APPROVED":
                continue
            if login == author:
                problems.append(f"@{login} approved their own pull request")
            elif user.get("type") == "Bot" or login.endswith("[bot]"):
                problems.append(f"@{login} is a bot")
            elif review.get("author_association") not in HUMAN_ASSOCIATIONS:
                problems.append(f"@{login} is not a member or collaborator")
            elif review.get("commit_id") != head_sha:
                problems.append(
                    f"@{login} approved {str(review.get('commit_id'))[:7]}, "
                    f"not the final head {head_sha[:7]}"
                )
            elif merged_at and review["submitted_at"] > merged_at:
                problems.append(f"@{login} approved after the merge")
            else:
                approvals.append(Approval(login, review["submitted_at"], review["commit_id"]))
        if len(approvals) < required:
            problems.insert(0, f"{len(approvals)} of {required} required approvals")

        result = PullReview(
            number=number,
            url=pull["html_url"],
            title=pull.get("title", ""),
            author=author,
            base=pull["base"]["ref"],
            head=pull["head"]["ref"],
            required=required,
            approvals=approvals,
            problems=problems,
        )
        self._reviews[number] = result
        return result


def _commit_message(commit: JsonDict) -> str:
    return commit["commit"]["message"].splitlines()[0] if commit["commit"]["message"] else ""


def check_commit(
    commit: JsonDict, release: JsonDict, repository: str, checker: ApprovalChecker
) -> CommitResult:
    """Trace one commit of a release to the pull requests that introduced it."""
    sha = commit["sha"]
    result = CommitResult(sha, commit["html_url"], _commit_message(commit), "failed", "")
    merged = [
        pull
        for pull in checker.github.commit_pulls(sha)
        if pull.get("merged_at") and pull["number"] != release["number"]
    ]
    sources = [pull for pull in merged if not is_stage_promotion(pull, repository)]
    if sources:
        result.sources = [checker.review(pull) for pull in sources]
        unapproved = [review for review in result.sources if not review.approved]
        if unapproved:
            result.reason = "; ".join(
                f"#{review.number}: {', '.join(review.problems)}" for review in unapproved
            )
        else:
            result.status = "approved"
        return result

    # Only a stage promotion's own merge commit is skipped. A commit that reached an earlier
    # stage some other way (a direct push) also appears in later releases, and must fail.
    for pull in merged:
        if pull.get("merge_commit_sha") == sha:
            kind = "release" if _is_forward(pull) else "back-merge"
            result.status = "skipped"
            result.reason = (
                f"merge commit of {kind} #{pull['number']} "
                f"({pull['head']['ref']} → {pull['base']['ref']})"
            )
            return result
    result.reason = "no merged pull request introduced this commit (direct push or cherry-pick)"
    return result


def _is_forward(pull: JsonDict) -> bool:
    return STAGES.index(pull["head"]["ref"]) < STAGES.index(pull["base"]["ref"])


def evaluate(
    github: Github,
    repository: str,
    number: int,
    *,
    mode: str = "enforce",
    minimum_approvals: int = 1,
    now: datetime | None = None,
    run_url: str | None = None,
) -> Report:
    pull = github.pull(number)
    previous = previous_stage(pull["base"]["ref"], github.branches())
    is_release = (
        previous is not None
        and pull["head"]["ref"] == previous
        and _head_repository(pull) == repository
    )
    checker = ApprovalChecker(github, minimum_approvals)
    commits: list[CommitResult] = []
    passed = False
    basis = ""

    commit_count = int(pull.get("commits", 0))
    traced = is_release and commit_count <= MAX_TRACED_COMMITS
    if traced:
        commits = [
            check_commit(commit, pull, repository, checker)
            for commit in github.pull_commits(number)
        ]
        if not any(commit.status == "failed" for commit in commits):
            passed = True
            basis = "every commit traces to a merged pull request approved by someone else"

    own_review: PullReview | None = None
    if not passed:
        # Once this check replaces the ruleset approvals on the base branch, the rules there
        # require none, and the configured minimum is what applies.
        own_review = checker.review(pull)
        passed = own_review.approved
        outcome = "was approved by a person" if passed else "needs a person's approval"
        if traced:
            basis = (
                f"not every commit traces to an approved pull request, so this release {outcome}"
            )
        elif is_release:
            basis = (
                f"this release has {commit_count} commits, more than the {MAX_TRACED_COMMITS} "
                f"the check traces, so it {outcome}"
            )
        else:
            basis = "not a release, so this pull request needs its own approval"

    return Report(
        repository=repository,
        pull=pull,
        previous_stage=previous,
        is_release=is_release,
        traced=traced,
        commit_count=commit_count,
        mode=mode,
        passed=passed,
        basis=basis,
        own_review=own_review,
        commits=commits,
        checked_at=(now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        run_url=run_url,
    )


def _cell(text: str) -> str:
    """Make arbitrary text safe inside a Markdown table cell."""
    return (
        text.replace("\\", "\\\\")
        .replace("|", "\\|")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("\n", " ")
    )


def verdict(report: Report) -> str:
    if report.passed:
        return "PASSED"
    if report.mode == "report":
        return "WOULD FAIL (report mode, not enforced)"
    return "FAILED"


def _approvers(review: PullReview) -> tuple[str, str]:
    if not review.approvals:
        return "—", "—"
    return (
        ", ".join(f"@{approval.login}" for approval in review.approvals),
        ", ".join(approval.submitted_at for approval in review.approvals),
    )


def render_summary(report: Report) -> str:
    pull = report.pull
    base, head = pull["base"]["ref"], pull["head"]["ref"]
    kind = "release" if report.is_release else "not a release"
    approved = sum(commit.status == "approved" for commit in report.commits)
    skipped = sum(commit.status == "skipped" for commit in report.commits)
    title = _cell(pull.get("title", ""))
    lines = [
        f"## Release approval check: {verdict(report)}",
        "",
        "| | |",
        "| --- | --- |",
        f"| Repository | `{report.repository}` |",
        f"| Pull request | [#{pull['number']}]({pull['html_url']}) {title} |",
        f"| Author | @{pull['user']['login']} |",
        f"| Change | `{head}` → `{base}` ({kind}) |",
        f"| Head commit | `{pull['head']['sha']}` |",
        f"| Decision | {_cell(report.basis)} |",
        f"| Mode | {report.mode} |",
        f"| Checked at | {report.checked_at} |",
    ]
    if report.run_url:
        lines.append(f"| Workflow run | {report.run_url} |")
    if report.is_release and not report.traced:
        lines.append(f"| Commits | {report.commit_count}, too many to trace |")
    elif report.is_release:
        lines.append(
            f"| Commits | {len(report.commits)} total: {approved} approved, {skipped} skipped, "
            f"{len(report.failing)} without an approved pull request |"
        )

    if report.own_review is not None:
        review = report.own_review
        approvers, times = _approvers(review)
        lines += [
            "",
            "### Approval of this pull request",
            "",
            "| Required | Approver | Approved at | Problems |",
            "| --- | --- | --- | --- |",
            f"| {review.required} | {approvers} | {times} | "
            f"{_cell('; '.join(review.problems)) or '—'} |",
        ]

    if report.failing:
        lines += ["", "### Commits without an approved pull request", ""]
        for commit in report.failing:
            lines.append(
                f"- [`{commit.sha[:7]}`]({commit.url}) {_cell(commit.message)}: "
                f"{_cell(commit.reason)}"
            )

    if report.commits:
        lines += [
            "",
            "### Every commit in this release",
            "",
            "| Commit | Source pull request | Author | Approver | Approved at | Result |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        for commit in report.commits:
            link = f"[`{commit.sha[:7]}`]({commit.url})"
            if not commit.sources:
                lines.append(
                    f"| {link} | — | — | — | — | {commit.status}: {_cell(commit.reason)} |"
                )
                continue
            for source in commit.sources:
                approvers, times = _approvers(source)
                result = "approved" if source.approved else f"failed: {'; '.join(source.problems)}"
                lines.append(
                    f"| {link} | [#{source.number}]({source.url}) {_cell(source.title)} "
                    f"(`{source.head}` → `{source.base}`) | @{source.author} | {approvers} | "
                    f"{times} | {_cell(result)} |"
                )
    lines.append("")
    if not report.passed:
        lines.append(
            "A person other than the author can approve this pull request on its latest commit, "
            "then re-run this check. Reviews do not re-trigger it on their own."
        )
        lines.append("")
    return "\n".join(lines)


def slack_line(report: Report) -> str:
    pull = report.pull

    def escape(text: str) -> str:
        return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

    return (
        f"Release approval check {verdict(report)}: <{pull['html_url']}|"
        f"{escape(report.repository)}#{pull['number']}> "
        f"`{escape(pull['head']['ref'])}` → `{escape(pull['base']['ref'])}`"
        + (f", {len(report.failing)} commit(s) without an approved PR" if report.failing else "")
    )


PostFunc = Callable[[str, bytes], None]


def _post(url: str, body: bytes) -> None:
    request = urllib.request.Request(  # noqa: S310 - webhook URL comes from an org secret.
        url, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(request, timeout=10):  # noqa: S310
        pass


def notify_slack(report: Report, webhook: str | None, post: PostFunc = _post) -> None:
    """Post one line to Slack; skip without a webhook and never fail the check over it."""
    if not webhook:
        return
    try:
        post(webhook, json.dumps({"text": slack_line(report)}).encode())
    except Exception as error:  # noqa: BLE001 - notification is best effort.
        print(f"::warning::Slack notification failed: {type(error).__name__}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY"))
    parser.add_argument("--pr", type=int, default=os.environ.get("PR_NUMBER"))
    args = parser.parse_args(argv)
    if not args.repo or not args.pr:
        parser.error("--repo and --pr (or GITHUB_REPOSITORY and PR_NUMBER) are required")

    mode = (
        "report" if os.environ.get("RELEASE_APPROVAL_MODE", "").lower() == "report" else ("enforce")
    )
    minimum = int(os.environ.get("RELEASE_APPROVAL_MIN_APPROVALS") or 1)
    run_url = None
    if os.environ.get("GITHUB_RUN_ID"):
        run_url = (
            f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
            f"{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}"
            f"/attempts/{os.environ.get('GITHUB_RUN_ATTEMPT', '1')}"
        )

    try:
        github = GithubClient(
            os.environ["GITHUB_TOKEN"],
            args.repo,
            os.environ.get("GITHUB_API_URL", "https://api.github.com"),
        )
        report = evaluate(
            github, args.repo, int(args.pr), mode=mode, minimum_approvals=minimum, run_url=run_url
        )
    except Exception as error:
        print(f"::error::Release approval check could not complete: {error}")
        return 0 if mode == "report" else 1

    summary = render_summary(report)
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary_path:
        with open(summary_path, "a", encoding="utf-8") as handle:
            handle.write(summary)
    print(summary)
    for commit in report.failing:
        print(f"::warning::{commit.sha[:7]} has no approved pull request: {commit.reason}")
    if not report.passed:
        print(f"::error::{report.basis}")

    notify_slack(report, os.environ.get("SLACK_RELEASE_WEBHOOK"))
    return 0 if report.passed or mode == "report" else 1


if __name__ == "__main__":
    sys.exit(main())
