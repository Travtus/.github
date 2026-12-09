# Future library
from __future__ import annotations

# Standard library
import os
import re
import subprocess
from pathlib import Path

# Third-party
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = (REPO_ROOT / ".github/workflows/publish_release.yaml").read_text()
DEFAULT_PATTERN = re.search(r"VERSION_PATTERN:\n(?:.*\n)*?\s+default: '(.*)'\n", WORKFLOW).group(1)
V_INSIDE_PATTERN = r'^[[:space:]]*version="v\([^"]*\)",[[:space:]]*$'


def _step_run(name: str) -> str:
    return re.search(rf"- name: {name}\n(?:.*\n)*?\s+run: (.*)\n", WORKFLOW).group(1)


def _run(
    tmp_path: Path, step: str, *, pattern: str = DEFAULT_PATTERN, before: str = ""
) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "VERSION_PATTERN": pattern,
        "BEFORE": before,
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
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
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


def test_reads_the_version_at_the_commit_before_the_push(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    before = _commit_version(tmp_path, "1.5.1")
    _commit_version(tmp_path, "1.5.2")
    result = _run(tmp_path, "Read previous version", before=before)
    assert result.returncode == 0, result.stdout + result.stderr
    assert _output(tmp_path) == "value=v1.5.1\n"


def test_fails_when_the_commit_before_the_push_is_unknown(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _commit_version(tmp_path, "1.5.1")
    result = _run(tmp_path, "Read previous version", before="0" * 40)
    assert result.returncode != 0
    assert _output(tmp_path) == ""
