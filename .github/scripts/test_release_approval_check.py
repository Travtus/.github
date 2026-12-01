# Standard library
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Third-party
import pytest

# First-party
import release_approval_check as rac

JsonDict = dict[str, Any]

REPO = "Travtus/example-service"
FOUR_STAGE = ["develop", "qa", "uat", "main", "feature/x"]
THREE_STAGE = ["develop", "uat", "main"]
MERGED = "2026-11-20T12:00:00Z"
BEFORE = "2026-11-20T11:00:00Z"
AFTER = "2026-11-20T13:00:00Z"
NOW = datetime(2026, 12, 1, 9, 30, tzinfo=UTC)
REPO_ROOT = Path(__file__).resolve().parents[2]


def pull(
    number: int,
    head: str,
    base: str,
    *,
    author: str = "alice",
    head_sha: str | None = None,
    merged_at: str | None = MERGED,
    merge_sha: str | None = None,
    head_repo: str | None = REPO,
    title: str | None = None,
) -> JsonDict:
    return {
        "number": number,
        "title": title or f"PR {number}",
        "html_url": f"https://github.com/{REPO}/pull/{number}",
        "user": {"login": author, "type": "User"},
        "head": {
            "ref": head,
            "sha": head_sha or f"head{number}",
            "repo": {"full_name": head_repo} if head_repo else None,
        },
        "base": {"ref": base, "sha": f"base{number}"},
        "merged_at": merged_at,
        "merge_commit_sha": merge_sha,
    }


def commit(sha: str, message: str = "Change things") -> JsonDict:
    return {
        "sha": sha,
        "html_url": f"https://github.com/{REPO}/commit/{sha}",
        "commit": {"message": message},
    }


def review(
    login: str,
    commit_id: str,
    *,
    state: str = "APPROVED",
    submitted_at: str = BEFORE,
    association: str = "MEMBER",
    user_type: str = "User",
) -> JsonDict:
    return {
        "user": {"login": login, "type": user_type},
        "state": state,
        "commit_id": commit_id,
        "submitted_at": submitted_at,
        "author_association": association,
    }


class FakeGithub:
    def __init__(
        self,
        *,
        pulls: list[JsonDict],
        branches: list[str] | None = None,
        pull_commits: dict[int, list[JsonDict]] | None = None,
        commit_pulls: dict[str, list[int]] | None = None,
        reviews: dict[int, list[JsonDict]] | None = None,
        rules: dict[str, JsonDict] | None = None,
    ) -> None:
        self.pulls = {p["number"]: p for p in pulls}
        self._branches = branches if branches is not None else FOUR_STAGE
        self._pull_commits = pull_commits or {}
        self._commit_pulls = commit_pulls or {}
        self._reviews = reviews or {}
        self._rules = rules or {}
        self.calls: list[str] = []

    def pull(self, number: int) -> JsonDict:
        return {"commits": len(self._pull_commits.get(number, [])), **self.pulls[number]}

    def pull_commits(self, number: int) -> list[JsonDict]:
        return self._pull_commits.get(number, [])

    def commit_pulls(self, sha: str) -> list[JsonDict]:
        self.calls.append(f"pulls of {sha}")
        return [self.pulls[n] for n in self._commit_pulls.get(sha, [])]

    def pull_reviews(self, number: int) -> list[JsonDict]:
        self.calls.append(f"reviews {number}")
        return self._reviews.get(number, [])

    def branches(self) -> list[str]:
        return self._branches

    def branch_rules(self, branch: str) -> list[JsonDict]:
        params = self._rules.get(branch)
        if params is None:
            return [{"type": "deletion"}]
        return [{"type": "deletion"}, {"type": "pull_request", "parameters": params}]


def release(number: int = 100, head: str = "uat", base: str = "main") -> JsonDict:
    return pull(number, head, base, author="releaser", merged_at=None)


def run(
    github: FakeGithub,
    number: int = 100,
    *,
    run_url: str | None = None,
) -> rac.Report:
    return rac.evaluate(
        github,
        REPO,
        number,
        now=NOW,
        run_url=run_url,
    )


# Release pull requests: tracing commits to the pull requests that introduced them.


def test_squash_merged_source_pr_with_final_head_approval_passes() -> None:
    github = FakeGithub(
        pulls=[release(), pull(10, "feature/a", "develop", merge_sha="sq10")],
        pull_commits={100: [commit("sq10")]},
        commit_pulls={"sq10": [10]},
        reviews={10: [review("bob", "head10")]},
    )

    report = run(github)

    assert report.is_release
    assert report.passed
    assert [c.status for c in report.commits] == ["approved"]
    assert report.commits[0].sources[0].approvals[0].login == "bob"
    assert report.own_review is None


def test_merge_commit_and_its_branch_commit_both_trace_to_the_source_pr() -> None:
    github = FakeGithub(
        pulls=[release(), pull(11, "feature/b", "develop", merge_sha="merge11")],
        pull_commits={100: [commit("work11"), commit("merge11", "Merge pull request #11")]},
        commit_pulls={"work11": [11], "merge11": [11]},
        reviews={11: [review("bob", "head11")]},
    )

    report = run(github)

    assert report.passed
    assert [c.status for c in report.commits] == ["approved", "approved"]
    assert github.calls.count("reviews 11") == 1  # each source PR is read once


def _stale_approval(develop_rules: JsonDict | None) -> FakeGithub:
    return FakeGithub(
        pulls=[release(), pull(12, "feature/c", "develop", merge_sha="m12")],
        pull_commits={100: [commit("m12")]},
        commit_pulls={"m12": [12]},
        reviews={12: [review("bob", "oldsha1")]},
        rules={"develop": develop_rules} if develop_rules is not None else None,
    )


def test_approval_on_an_older_commit_counts_by_default() -> None:
    # Teams that fix review comments after approval keep that approval.
    report = run(_stale_approval({"required_approving_review_count": 1}))

    assert report.passed
    assert report.commits[0].sources[0].approvals[0].commit_id == "oldsha1"


@pytest.mark.parametrize("setting", ["dismiss_stale_reviews_on_push", "require_last_push_approval"])
def test_branch_rules_can_require_approval_of_the_final_head(setting: str) -> None:
    report = run(_stale_approval({"required_approving_review_count": 1, setting: True}))

    assert not report.passed
    assert report.failing[0].sha == "m12"
    assert "not the final head head12 that develop rules require" in report.failing[0].reason


def test_self_approval_does_not_count() -> None:
    github = FakeGithub(
        pulls=[release(), pull(13, "feature/d", "develop", author="alice", merge_sha="m13")],
        pull_commits={100: [commit("m13")]},
        commit_pulls={"m13": [13]},
        reviews={13: [review("alice", "head13")]},
    )

    report = run(github)

    assert not report.passed
    assert "@alice approved their own pull request" in report.failing[0].reason


def test_direct_push_with_no_pull_request_fails() -> None:
    github = FakeGithub(
        pulls=[release()],
        pull_commits={100: [commit("pushed1", "Quick fix")]},
    )

    report = run(github)

    assert not report.passed
    assert report.failing[0].sha == "pushed1"
    assert "direct push or cherry-pick" in report.failing[0].reason


def test_direct_push_that_rode_an_earlier_release_still_fails() -> None:
    # A commit pushed straight to develop is "introduced" by the develop -> qa release that
    # carried it. Only that release's own merge commit may be skipped.
    github = FakeGithub(
        pulls=[release(), pull(90, "develop", "qa", merge_sha="rel90")],
        pull_commits={100: [commit("pushed2"), commit("rel90")]},
        commit_pulls={"pushed2": [90], "rel90": [90]},
    )

    report = run(github)

    assert not report.passed
    assert [c.status for c in report.commits] == ["failed", "skipped"]


def test_back_merge_and_earlier_release_merge_commits_are_skipped() -> None:
    github = FakeGithub(
        pulls=[
            release(),
            pull(80, "main", "develop", merge_sha="back80"),
            pull(81, "qa", "uat", merge_sha="rel81"),
        ],
        pull_commits={100: [commit("back80"), commit("rel81")]},
        commit_pulls={"back80": [80], "rel81": [81]},
    )

    report = run(github)

    assert report.passed
    reasons = [c.reason for c in report.commits]
    assert reasons == [
        "merge commit of back-merge #80 (main → develop)",
        "merge commit of release #81 (qa → uat)",
    ]


def test_hotfix_commits_coming_back_through_a_release_trace_to_the_hotfix_pr() -> None:
    github = FakeGithub(
        pulls=[release(), pull(70, "hotfix/login", "main", merge_sha="hf70")],
        pull_commits={100: [commit("hf70")]},
        commit_pulls={"hf70": [70]},
        reviews={70: [review("bob", "head70")]},
    )

    assert run(github).passed


def test_every_source_pr_of_a_commit_must_be_approved() -> None:
    github = FakeGithub(
        pulls=[
            release(),
            pull(14, "feature/e", "develop"),
            pull(15, "feature/e", "uat"),
        ],
        pull_commits={100: [commit("shared")]},
        commit_pulls={"shared": [14, 15]},
        reviews={14: [review("bob", "head14")]},
    )

    report = run(github)

    assert not report.passed
    assert report.failing[0].reason.startswith("#15: 0 of 1 required approvals")


def test_unmerged_pull_requests_and_the_release_itself_are_not_sources() -> None:
    github = FakeGithub(
        pulls=[release(), pull(16, "feature/f", "develop", merged_at=None)],
        pull_commits={100: [commit("c16")]},
        commit_pulls={"c16": [16, 100]},
        reviews={16: [review("bob", "head16")]},
    )

    report = run(github)

    assert not report.passed
    assert "direct push" in report.failing[0].reason


def test_release_with_an_unapproved_commit_falls_back_to_approval_of_the_release() -> None:
    github = FakeGithub(
        pulls=[release()],
        pull_commits={100: [commit("pushed3")]},
        reviews={100: [review("carol", "head100", submitted_at=AFTER)]},
    )

    report = run(github)

    assert report.passed
    assert report.own_review is not None
    assert report.own_review.approvals[0].login == "carol"
    assert "approved by a person" in report.basis
    assert report.failing  # the unapproved commit stays on the record


def test_release_fallback_needs_a_person_other_than_the_release_author() -> None:
    github = FakeGithub(
        pulls=[release()],
        pull_commits={100: [commit("pushed4")]},
        reviews={100: [review("releaser", "head100")]},
    )

    report = run(github)

    assert not report.passed
    assert "needs a person's approval" in report.basis


def test_a_release_too_big_to_trace_needs_a_persons_approval() -> None:
    many = [commit(f"c{i}") for i in range(250)]
    github = FakeGithub(
        pulls=[release()],
        pull_commits={100: many},
        commit_pulls={f"c{i}": [17] for i in range(250)},
    )

    report = run(github)

    assert not report.passed
    assert not report.traced
    assert report.commits == []
    assert not any(call.startswith("pulls of") for call in github.calls)
    assert "this release has 250 commits, more than the 249 the check traces" in report.basis
    assert "| Commits | 250, too many to trace |" in rac.render_summary(report)

    github._reviews[100] = [review("carol", "head100")]
    assert run(github).passed


def test_a_release_at_the_limit_is_traced() -> None:
    many = [commit(f"c{i}") for i in range(249)]
    github = FakeGithub(
        pulls=[release(), pull(17, "feature/g", "develop")],
        pull_commits={100: many},
        commit_pulls={f"c{i}": [17] for i in range(249)},
        reviews={17: [review("bob", "head17")]},
    )

    report = run(github)

    assert report.traced
    assert report.passed
    assert len(report.commits) == 249


# Approval rules.


def test_approval_submitted_after_the_merge_does_not_count() -> None:
    github = FakeGithub(
        pulls=[release(), pull(20, "feature/h", "develop", merge_sha="m20")],
        pull_commits={100: [commit("m20")]},
        commit_pulls={"m20": [20]},
        reviews={20: [review("bob", "head20", submitted_at=AFTER)]},
    )

    report = run(github)

    assert not report.passed
    assert "@bob approved after the merge" in report.failing[0].reason


def test_required_approvals_follow_the_branch_rulesets() -> None:
    github = FakeGithub(
        pulls=[release(), pull(21, "feature/i", "develop", merge_sha="m21")],
        pull_commits={100: [commit("m21")]},
        commit_pulls={"m21": [21]},
        reviews={21: [review("bob", "head21")]},
        rules={"develop": {"required_approving_review_count": 2}},
    )

    report = run(github)

    assert not report.passed
    assert "1 of 2 required approvals" in report.failing[0].reason

    github._reviews[21].append(review("dave", "head21"))
    assert run(github).passed


def test_one_approval_is_needed_when_the_rulesets_require_none() -> None:
    github = FakeGithub(
        pulls=[pull(30, "hotfix/a", "main", merged_at=None)],
        reviews={30: [review("bob", "head30")]},
        rules={"main": {"required_approving_review_count": 0}},
    )

    assert run(github, 30).passed
    github._reviews[30] = []
    assert not run(github, 30).passed


def test_bot_approvals_do_not_count() -> None:
    bot = review("copilot[bot]", "head30", user_type="Bot")
    github = FakeGithub(pulls=[pull(30, "hotfix/a", "main", merged_at=None)], reviews={30: [bot]})

    report = run(github, 30)

    assert not report.passed
    assert report.own_review is not None
    assert "@copilot[bot] is a bot" in report.own_review.problems


def test_approval_counts_whatever_author_association_github_token_sees() -> None:
    # GITHUB_TOKEN cannot see private org membership, so a member's review can come back as
    # CONTRIBUTOR or NONE in Actions. That must not discard the approval.
    github = FakeGithub(
        pulls=[pull(30, "hotfix/a", "main", merged_at=None)],
        reviews={30: [review("bob", "head30", association="CONTRIBUTOR")]},
    )

    assert run(github, 30).passed


@pytest.mark.parametrize(
    ("states", "approved"),
    [
        (["APPROVED", "CHANGES_REQUESTED"], False),
        (["CHANGES_REQUESTED", "APPROVED"], True),
        (["APPROVED", "COMMENTED"], True),
        (["DISMISSED"], False),
    ],
)
def test_the_reviewers_latest_decision_wins(states: list[str], approved: bool) -> None:
    github = FakeGithub(
        pulls=[pull(30, "hotfix/a", "main", merged_at=None)],
        reviews={30: [review("bob", "head30", state=state) for state in states]},
    )

    assert run(github, 30).passed is approved


# Which pull requests count as releases.


def test_hotfix_pr_passes_on_its_own_approval_and_fails_without_one() -> None:
    hotfix = pull(31, "hotfix/b", "main", merged_at=None)
    approved = FakeGithub(pulls=[hotfix], reviews={31: [review("bob", "head31")]})
    unapproved = FakeGithub(pulls=[hotfix])

    report = run(approved, 31)
    assert report.passed
    assert not report.is_release
    assert report.commits == []
    assert not run(unapproved, 31).passed


@pytest.mark.parametrize(
    ("branches", "head", "base", "is_release"),
    [
        (FOUR_STAGE, "develop", "qa", True),
        (FOUR_STAGE, "qa", "uat", True),
        (FOUR_STAGE, "develop", "uat", False),  # qa exists, so it cannot be skipped
        (THREE_STAGE, "develop", "uat", True),
        (["develop", "main"], "develop", "main", True),
        (FOUR_STAGE, "feature/x", "main", False),
        (FOUR_STAGE, "main", "develop", False),
    ],
)
def test_release_pairs_follow_the_stages_the_repository_has(
    branches: list[str], head: str, base: str, is_release: bool
) -> None:
    github = FakeGithub(pulls=[pull(40, head, base, merged_at=None)], branches=branches)

    assert run(github, 40).is_release is is_release


def test_a_stage_named_branch_from_a_fork_is_not_a_release() -> None:
    github = FakeGithub(pulls=[pull(41, "uat", "main", merged_at=None, head_repo="evil/fork")])

    assert not run(github, 41).is_release


# The job summary is the audit record.


def test_summary_records_the_decision_and_every_commit() -> None:
    github = FakeGithub(
        pulls=[
            release(),
            pull(10, "feature/a", "develop", merge_sha="sq10", title="Add | pipes <b>"),
            pull(81, "qa", "uat", merge_sha="rel81"),
        ],
        pull_commits={100: [commit("sq10"), commit("rel81"), commit("pushed5", "Hot | fix")]},
        commit_pulls={"sq10": [10], "rel81": [81]},
        reviews={10: [review("bob", "head10")]},
    )

    summary = rac.render_summary(run(github, run_url="https://example.test/run/1"))

    assert summary.startswith("## Release approval check: FAILED")
    assert "| Change | `uat` → `main` (release) |" in summary
    assert "| Checked at | 2026-12-01T09:30:00Z |" in summary
    assert "| Workflow run | https://example.test/run/1 |" in summary
    assert "3 total: 1 approved, 1 skipped, 1 without an approved pull request" in summary
    assert "Add \\| pipes &lt;b&gt;" in summary
    assert f"| @alice | @bob | {BEFORE} | approved |" in summary
    assert "skipped: merge commit of release #81 (qa → uat)" in summary
    assert "### Commits without an approved pull request" in summary
    assert "Hot \\| fix" in summary
    assert "then re-run this check" in summary


# Entry point.


@pytest.fixture
def ci_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setenv("GITHUB_REPOSITORY", REPO)
    monkeypatch.setenv("PR_NUMBER", "30")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.delenv("SLACK_RELEASE_WEBHOOK", raising=False)
    return summary


def _use_fake(monkeypatch: pytest.MonkeyPatch, github: FakeGithub) -> None:
    monkeypatch.setattr(rac, "GithubClient", lambda *_args: github)


def test_main_fails_closed_by_default(monkeypatch: pytest.MonkeyPatch, ci_env: Path) -> None:
    _use_fake(monkeypatch, FakeGithub(pulls=[pull(30, "hotfix/a", "main", merged_at=None)]))

    assert rac.main([]) == 1
    assert "FAILED" in ci_env.read_text()


def test_main_fails_when_github_cannot_be_read(
    monkeypatch: pytest.MonkeyPatch, ci_env: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(*_args: str) -> FakeGithub:
        raise RuntimeError("HTTP 502")

    monkeypatch.setattr(rac, "GithubClient", broken)

    assert rac.main([]) == 1
    assert "could not complete: HTTP 502" in capsys.readouterr().out


def test_main_passes_an_approved_pr(monkeypatch: pytest.MonkeyPatch, ci_env: Path) -> None:
    github = FakeGithub(
        pulls=[pull(30, "hotfix/a", "main", merged_at=None)],
        reviews={30: [review("bob", "head30")]},
    )
    _use_fake(monkeypatch, github)

    assert rac.main([]) == 0


# Slack.


def _hotfix_report() -> rac.Report:
    return run(FakeGithub(pulls=[pull(30, "hotfix/<a>", "main", merged_at=None)]), 30)


def test_slack_is_skipped_without_a_webhook() -> None:
    posted: list[bytes] = []

    rac.notify_slack(_hotfix_report(), None, post=lambda _url, body: posted.append(body))

    assert posted == []


def test_slack_gets_one_escaped_line() -> None:
    posted: list[tuple[str, bytes]] = []

    rac.notify_slack(
        _hotfix_report(), "https://hooks.example", post=lambda u, b: posted.append((u, b))
    )

    url, body = posted[0]
    text = json.loads(body)["text"]
    assert url == "https://hooks.example"
    assert "\n" not in text
    assert text.startswith("Release approval check FAILED: <https://github.com/")
    assert "hotfix/&lt;a&gt;" in text


def test_slack_failure_does_not_fail_the_check(capsys: pytest.CaptureFixture[str]) -> None:
    def broken(_url: str, _body: bytes) -> None:
        raise OSError("connection refused")

    rac.notify_slack(_hotfix_report(), "https://hooks.example", post=broken)

    assert "::warning::Slack notification failed: OSError" in capsys.readouterr().out


# Plumbing.


def test_next_link_is_read_from_the_link_header() -> None:
    header = (
        '<https://api.github.com/x?page=2>; rel="next", '
        '<https://api.github.com/x?page=5>; rel="last"'
    )

    assert rac._next_link(header) == "https://api.github.com/x?page=2"
    assert rac._next_link('<https://api.github.com/x?page=1>; rel="prev"') is None


def test_workflow_only_reads_and_runs_on_pull_request() -> None:
    workflow = (REPO_ROOT / ".github/workflows/release_approval_check.yml").read_text()

    assert "on:\n  pull_request:\n\n" in workflow
    assert "permissions:\n  contents: read\n  pull-requests: read\n" in workflow
    assert "write" not in workflow
    assert "ref: ${{ github.workflow_sha }}" in workflow
    assert "persist-credentials: false" in workflow


def test_readme_documents_the_check() -> None:
    readme = (REPO_ROOT / "README.md").read_text()

    assert "### `release_approval_check.yml`" in readme
    assert "SLACK_RELEASE_WEBHOOK" in readme
    assert "pull_request_review" in readme
