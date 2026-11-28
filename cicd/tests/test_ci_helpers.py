"""`logged_step` in cicd/ci_helpers.sh, which routes a job's bulk output to a file.

Building the devenv profile is about a megabyte of a job's output in every job in the
pipeline, and a runner stops collecting the trace at `output_limit`. The helper keeps
that out of the trace, and the two things it must not get wrong are the status it
answers with -- a swallowed failure would let a job carry on with no devenv shell -- and
the tail it prints, which is all that is left of a failure.
"""

import os
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
HELPERS = REPO_ROOT / "cicd" / "ci_helpers.sh"

# The helper names its directory after the job, so a run outside CI is pinned here
# rather than left to CI_JOB_NAME_SLUG -- and DEVENV_LOG_DIR itself is pinned because
# the child inherits the environment, where a developer may already have one.
LOG_DIR = "devenv-logs"


def run_logged_step(
    workdir: Path, name: str, command: str
) -> subprocess.CompletedProcess[str]:
    """Source the helpers under POSIX sh and run one logged step in workdir."""
    return subprocess.run(
        ["sh", "-c", f". {HELPERS}\nlogged_step {name} sh -c '{command}'\n"],
        cwd=workdir,
        capture_output=True,
        text=True,
        check=False,
        env=dict(os.environ, DEVENV_LOG_DIR=LOG_DIR),
    )


def test_a_successful_step_keeps_its_output_out_of_the_trace(tmp_path: Path) -> None:
    result = run_logged_step(tmp_path, "build", "echo colliding subpath; exit 0")

    assert result.returncode == 0
    assert "colliding subpath" not in result.stdout + result.stderr
    # Nothing reads it, and every job in the pipeline would collect it.
    assert not (tmp_path / LOG_DIR / "build.log").exists()


def test_a_failed_step_prints_only_the_tail_and_keeps_its_status(
    tmp_path: Path,
) -> None:
    result = run_logged_step(
        tmp_path,
        "build",
        "seq 1 500 | sed s/^/line-/; echo the real reason >&2; exit 3",
    )

    assert result.returncode == 3
    assert "the real reason" in result.stderr
    # The tail is there, and only the tail: dumping the whole log back into the
    # trace is the bug this helper exists to fix.
    assert "line-500" in result.stderr
    assert "line-1\n" not in result.stderr
    assert (tmp_path / LOG_DIR / "build.log").read_text().endswith("the real reason\n")
