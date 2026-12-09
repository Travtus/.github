# Future library
from __future__ import annotations

# Standard library
import json
import os
import re
import subprocess
import textwrap
from pathlib import Path

# Third-party
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (REPO_ROOT / ".github/workflows/publish_release.yaml").read_text()
DEFAULT_PATTERN = re.findall(r"VERSION_PATTERN:\n(?:.*\n)*?\s+default: '(.*)'\n", WORKFLOW)[0]
V_INSIDE_PATTERN = r'^[[:space:]]*version="v\([^"]*\)",[[:space:]]*$'


def _step_run(name: str) -> str:
    return re.findall(rf"- name: {name}\n(?:.*\n)*?\s+run: (.*)\n", WORKFLOW)[0]


def _step_block(name: str) -> str:
    return re.findall(rf"- name: {name}\n((?:(?!      - ).*\n)*)", WORKFLOW)[0]


def _env_entries(section: str) -> dict[str, str]:
    return dict(re.findall(r"^\s+(\w+): \$\{\{ (.+?) \}\}$", section, re.M))


def _workflow_env(step: str, expressions: dict[str, str]) -> dict[str, str]:
    job_env = "".join(re.findall(r"^    env:\n((?:      .*\n)+)", WORKFLOW, re.M))
    step_env = "".join(re.findall(r"^\s+env:\n((?:\s+\w+: \$\{\{.*\n)+)", _step_block(step), re.M))
    entries = {**_env_entries(job_env), **_env_entries(step_env)}
    return {key: expressions[expr] for key, expr in entries.items()}


def _run(
    tmp_path: Path, step: str, *, pattern: str = DEFAULT_PATTERN, before: str = ""
) -> subprocess.CompletedProcess[str]:
    expressions = {"inputs.VERSION_PATTERN": pattern, "github.event.before": before}
    env = {
        **os.environ,
        **_workflow_env(step, expressions),
        "GITHUB_OUTPUT": str(tmp_path / "out"),
    }
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", _step_run(step)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _output(tmp_path: Path) -> str:
    out = tmp_path / "out"
    return out.read_text() if out.exists() else ""


@pytest.mark.parametrize(
    ("line", "pattern", "expected"),
    [
        ('    version="1.5.2",', DEFAULT_PATTERN, "value=v1.5.2\n"),
        ('    version="v1.412.0",', V_INSIDE_PATTERN, "value=v1.412.0\n"),
    ],
)
def test_tags_the_version_line_of_setup_py(
    tmp_path: Path, line: str, pattern: str, expected: str
) -> None:
    (tmp_path / "setup.py").write_text(f"setup(\n    name='x',\n{line}\n)\n")
    result = _run(tmp_path, "Read and validate version", pattern=pattern)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _output(tmp_path) == expected


@pytest.mark.parametrize(
    "setup_py",
    [
        'version="v1.5.3",\n',
        'version="1.5.3rc1",\n',
        'version="1.5.3",\nversion="1.5.4",\n',
        'name="x",\n',
        None,
    ],
)
def test_rejects_a_version_that_is_not_x_y_z(tmp_path: Path, setup_py: str | None) -> None:
    if setup_py is not None:
        (tmp_path / "setup.py").write_text(setup_py)
    result = _run(tmp_path, "Read and validate version")
    assert result.returncode != 0
    assert _output(tmp_path) == ""


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        [
            "git",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.com",
            *args,
        ],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _commit_version(repo: Path, version: str) -> str:
    (repo / "setup.py").write_text(f'    version="{version}",\n')
    _git(repo, "add", "setup.py")
    _git(repo, "commit", "-qm", version)
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("first", "second", "pattern", "expected"),
    [
        ("1.5.1", "1.5.2", DEFAULT_PATTERN, "value=v1.5.1\n"),
        ("v1.5.1", "v1.5.2", V_INSIDE_PATTERN, "value=v1.5.1\n"),
    ],
)
def test_reads_the_version_at_the_commit_before_the_push(
    tmp_path: Path, first: str, second: str, pattern: str, expected: str
) -> None:
    _git(tmp_path, "init", "-q")
    before = _commit_version(tmp_path, first)
    _commit_version(tmp_path, second)
    result = _run(tmp_path, "Read previous version", pattern=pattern, before=before)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _output(tmp_path) == expected


def test_fails_when_the_commit_before_the_push_is_unknown(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _commit_version(tmp_path, "1.5.1")
    result = _run(tmp_path, "Read previous version", before="0" * 40)
    assert result.returncode != 0
    assert _output(tmp_path) == ""


NODE_HARNESS = """
const calls = [];
const lookup = JSON.parse(process.env.LOOKUP);
const github = {
  rest: {
    repos: {
      getReleaseByTag: async (args) => {
        calls.push(["getReleaseByTag", args]);
        if (lookup.status) throw Object.assign(new Error("lookup failed"), { status: lookup.status });
        return { data: { id: lookup.id } };
      },
      createRelease: async (args) => { calls.push(["createRelease", args]); return { data: {} }; },
      updateRelease: async (args) => { calls.push(["updateRelease", args]); return { data: {} }; },
    },
  },
};
const context = { repo: { owner: "o", repo: "r" }, sha: "abc" };
const core = {
  info: (message) => calls.push(["info", message]),
  setOutput: (name, value) => calls.push(["setOutput", name, value]),
};
const run = new (Object.getPrototypeOf(async () => {}).constructor)(
  "github", "context", "core", process.env.STEP_SCRIPT
);
run(github, context, core)
  .catch(() => { process.exitCode = 1; })
  .finally(() => console.log(JSON.stringify(calls)));
"""


def _step_script(name: str) -> str:
    block = _step_block(name).split("script: |\n", 1)[1]
    return textwrap.dedent("".join(re.findall(r"^ {12}.*\n", block, re.M)))


def _run_script(
    tmp_path: Path, step: str, lookup: dict[str, int]
) -> tuple[int, list[list[object]]]:
    harness = tmp_path / "harness.js"
    harness.write_text(NODE_HARNESS)
    result = subprocess.run(
        ["node", str(harness)],
        env={
            **os.environ,
            "STEP_SCRIPT": _step_script(step),
            "VERSION": "v1.5.2",
            "LOOKUP": json.dumps(lookup),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode, json.loads(result.stdout)


def _calls(calls: list[list[object]], name: str) -> list[list[object]]:
    return [call for call in calls if call[0] == name]


def test_creates_the_release_when_the_tag_has_none(tmp_path: Path) -> None:
    code, calls = _run_script(tmp_path, "Create release", {"status": 404})
    assert code == 0
    assert _calls(calls, "createRelease") == [
        [
            "createRelease",
            {
                "owner": "o",
                "repo": "r",
                "tag_name": "v1.5.2",
                "target_commitish": "abc",
                "name": "v1.5.2",
                "generate_release_notes": True,
                "make_latest": "false",
            },
        ]
    ]
    assert _calls(calls, "setOutput") == [["setOutput", "ran", "true"]]


def test_keeps_an_existing_release(tmp_path: Path) -> None:
    code, calls = _run_script(tmp_path, "Create release", {"id": 7})
    assert code == 0
    assert _calls(calls, "createRelease") == []
    assert _calls(calls, "info") == [["info", "Release v1.5.2 already exists"]]
    assert _calls(calls, "setOutput") == [["setOutput", "ran", "true"]]


def test_fails_when_the_release_lookup_errors(tmp_path: Path) -> None:
    code, calls = _run_script(tmp_path, "Create release", {"status": 500})
    assert code != 0
    assert _calls(calls, "createRelease") == []
    assert _calls(calls, "setOutput") == []


def test_marks_the_release_found_by_tag_as_latest(tmp_path: Path) -> None:
    code, calls = _run_script(tmp_path, "Mark version as latest", {"id": 7})
    assert code == 0
    assert _calls(calls, "updateRelease") == [
        ["updateRelease", {"owner": "o", "repo": "r", "release_id": 7, "make_latest": "true"}]
    ]
