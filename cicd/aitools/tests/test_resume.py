"""Unit tests for working out which step a rerun of an issue starts at.

The phase comes from git and GitLab rather than from anything a run writes down, so the
cases worth covering are the states a crashed run actually leaves behind.
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from git import Repo
from requests.exceptions import SSLError

from aitools.models import BranchProgress, BranchWorktree
from aitools.resume import (
    branch_progress,
    detect_resume_point,
    resume_note,
    resume_point_from_branch,
)
from aitools.tests.conftest import build_branch_checkout

BRANCH = "463-resume"
TARGET = "main"
HEAD_SHA = "f00dcafef00dcafef00dcafef00dcafef00dcafe"


@pytest.fixture(name="worktree")
def fixture_worktree(tmp_path, hooks_path):
    """A branch checkout whose origin holds `main` and the branch, both at the base."""
    return build_branch_checkout(tmp_path, hooks_path, BRANCH, TARGET)


def _commit(worktree: BranchWorktree, text: str) -> None:
    (Path(worktree.path) / "thing.py").write_text(text, encoding="utf-8")
    worktree.repo.git.add("-A")
    worktree.repo.git.commit("-m", "feat(core): do the thing")


def _mr(title: str = "feat(core): do the thing") -> MagicMock:
    mr = MagicMock()
    mr.title = title
    mr.target_branch = TARGET
    return mr


def _project_with_pipeline(sha: str, status: str) -> MagicMock:
    pipeline = MagicMock()
    pipeline.id = 7
    pipeline.sha = sha
    pipeline.status = status
    project = MagicMock()
    project.pipelines.get.return_value = pipeline
    return project


class TestBranchProgress:
    def test_an_untouched_branch_has_nothing_to_resume(self, worktree):
        progress = branch_progress(worktree, TARGET)

        assert progress == BranchProgress(own_commits=0, unpushed=0, dirty=False)

    def test_a_committed_but_unpushed_branch_counts_its_own_commits(self, worktree):
        _commit(worktree, "done\n")

        progress = branch_progress(worktree, TARGET)

        assert progress.own_commits == 1
        assert progress.unpushed == 1
        assert progress.dirty is False

    def test_a_branch_cut_from_an_unfetched_tip_carries_nothing(self, worktree):
        """The target moves under the checkout every run of this command shares.

        A branch GitLab has just cut from the target's real tip holds no work, however
        far behind this checkout's `origin/<target>` happens to be.
        """
        upstream = Repo(worktree.repo.remotes.origin.url)
        (Path(str(upstream.working_dir)) / "README.md").write_text(
            "moved\n", encoding="utf-8"
        )
        upstream.git.add("-A")
        upstream.git.commit("-m", "docs(readme): move the target on")
        upstream.git.branch("-f", BRANCH, TARGET)

        # What acquiring the worktree does: the branch alone is fetched and the checkout
        # is put on it, leaving `origin/<target>` at whatever it already said.
        worktree.repo.git.fetch("origin", BRANCH)
        worktree.repo.git.reset("--hard", f"origin/{BRANCH}")

        assert branch_progress(worktree, TARGET).own_commits == 0


class TestResumePointFromBranch:
    def test_a_dirty_checkout_goes_back_to_the_agent(self):
        """An interrupted agent leaves edits behind however far the run otherwise
        got."""
        point = resume_point_from_branch(
            BranchProgress(own_commits=3, unpushed=0, dirty=True)
        )

        assert point is not None
        assert point.phase == "implement"

    def test_an_empty_branch_goes_back_to_the_agent(self):
        point = resume_point_from_branch(
            BranchProgress(own_commits=0, unpushed=0, dirty=False)
        )

        assert point is not None
        assert point.phase == "implement"

    def test_committed_work_that_never_reached_origin_resumes_at_the_push(self):
        point = resume_point_from_branch(
            BranchProgress(own_commits=2, unpushed=2, dirty=False)
        )

        assert point is not None
        assert point.phase == "push"

    def test_a_pushed_branch_leaves_the_answer_to_the_merge_request(self):
        assert (
            resume_point_from_branch(
                BranchProgress(own_commits=2, unpushed=0, dirty=False)
            )
            is None
        )


class TestDetectResumePoint:
    PUSHED = BranchProgress(own_commits=1, unpushed=0, dirty=False)

    def test_a_passed_pipeline_on_an_undrafted_mr_is_already_done(self):
        project = _project_with_pipeline(HEAD_SHA, "success")

        point = detect_resume_point(project, _mr(), self.PUSHED, HEAD_SHA)

        assert point.phase == "done"
        assert point.pipeline is not None

    def test_a_passed_pipeline_under_a_draft_title_still_owes_the_undraft(self):
        project = _project_with_pipeline(HEAD_SHA, "success")

        point = detect_resume_point(
            project, _mr("Draft: feat(core): do the thing"), self.PUSHED, HEAD_SHA
        )

        assert point.phase == "green"

    def test_a_pipeline_for_an_older_commit_does_not_count(self):
        project = _project_with_pipeline("0" * 40, "success")

        point = detect_resume_point(project, _mr(), self.PUSHED, HEAD_SHA)

        assert point.phase == "pipeline"

    def test_a_dropped_connection_is_an_answer_rather_than_a_crash(self):
        """Python-gitlab lets its transport's failures through as requests errors.

        A run measured in hours must not end on one request that did not land, and a
        `GitlabError`-only catch does not see these at all.
        """
        project = MagicMock()
        mr = _mr()
        mr.pipelines.list.side_effect = SSLError("EOF in violation of protocol")

        point = detect_resume_point(project, mr, self.PUSHED, HEAD_SHA)

        assert point.phase == "pipeline"

    def test_a_running_pipeline_resumes_in_the_green_loop(self):
        project = _project_with_pipeline(HEAD_SHA, "running")

        point = detect_resume_point(project, _mr(), self.PUSHED, HEAD_SHA)

        assert point.phase == "green"


class TestResumeNote:
    def test_a_fresh_branch_gets_no_note(self):
        assert resume_note(BranchProgress(0, 0, False), TARGET) == ""

    def test_a_branch_with_work_names_what_is_on_it(self):
        note = resume_note(
            BranchProgress(own_commits=2, unpushed=2, dirty=True), TARGET
        )

        assert "2 commit(s)" in note
        assert "uncommitted changes" in note
        assert f"origin/{TARGET}..HEAD" in note
