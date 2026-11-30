"""Unit tests for picking a branch's checkout back up after a stopped run.

These build real repositories: what they cover is the state git leaves behind when a
merge is interrupted, and what merging a moved target into a branch does, neither of
which a test double reproduces.
"""

from pathlib import Path

import pytest
from git import Repo

from aitools.branch_update import (
    conclude_merge,
    files_with_conflict_markers,
    integrate_remote_branch,
    merge_in_progress,
    merge_target_into_branch,
    push_branch,
    refresh_for_change,
)
from aitools.models import BranchWorktree
from aitools.tests.conftest import build_branch_checkout, configure_repo

BRANCH = "440-rank"
TARGET = "main"
CONTESTED = "contested.txt"


def _diverge(path: Path, repo: Repo) -> None:
    """Give TARGET and BRANCH a commit each that changes the same line."""
    contested = path / CONTESTED
    contested.write_text("base\n", encoding="utf-8")
    repo.git.add("-A")
    repo.git.commit("-m", "initial")

    repo.git.checkout("-b", BRANCH)
    contested.write_text("ours\n", encoding="utf-8")
    repo.git.add("-A")
    repo.git.commit("-m", "feat: ours")

    repo.git.checkout(TARGET)
    contested.write_text("theirs\n", encoding="utf-8")
    repo.git.add("-A")
    repo.git.commit("-m", "feat: theirs")

    repo.git.checkout(BRANCH)


@pytest.fixture(name="unresolved")
def fixture_unresolved(tmp_path, hooks_path):
    """A checkout stopped mid-merge with the conflict still in the file.

    This is what git leaves the moment a merge conflicts: MERGE_HEAD set, the path
    unmerged, and `<<<<<<<` markers in the working copy.
    """
    path = tmp_path / "work"
    repo = Repo.init(path, initial_branch=TARGET)
    configure_repo(repo, hooks_path)
    _diverge(path, repo)
    repo.git.merge(TARGET, "--no-edit", with_exceptions=False)

    return BranchWorktree(
        repo=repo, path=str(path), branch=BRANCH, created=False, in_place=False
    )


@pytest.fixture(name="conflicted")
def fixture_conflicted(unresolved):
    """The same checkout with the conflict resolved the way the agent would.

    This is what a run killed between resolving a conflict and committing it leaves:
    MERGE_HEAD is set, nothing carries markers, and the resolution sits in the index.
    """
    (Path(unresolved.path) / CONTESTED).write_text(
        "ours and theirs\n", encoding="utf-8"
    )
    unresolved.repo.git.add("-A")
    return unresolved


class TestFilesWithConflictMarkers:
    """The only guard between a half-resolved file and a `commit --no-verify`."""

    def test_a_file_still_carrying_markers_is_reported(self, unresolved):
        assert files_with_conflict_markers(unresolved, [CONTESTED]) == [CONTESTED]

    def test_a_rewritten_file_is_resolved_however_it_is_staged(self, conflicted):
        """Git still calls the path unmerged; what is in the file is the answer."""
        assert not files_with_conflict_markers(conflicted, [CONTESTED])

    def test_a_file_that_is_gone_was_resolved_by_deleting_it(self, unresolved):
        (Path(unresolved.path) / CONTESTED).unlink()

        assert not files_with_conflict_markers(unresolved, [CONTESTED])


class TestConcludeMerge:
    def test_an_interrupted_merge_is_recognised(self, conflicted):
        assert merge_in_progress(conflicted) is True

    def test_a_resolved_merge_is_committed_rather_than_left(self, conflicted):
        """Git refuses every later merge until this one is concluded, so nothing else
        about the branch can make progress while it sits here."""
        assert conclude_merge(conflicted, TARGET) == ""

        assert merge_in_progress(conflicted) is False
        assert conflicted.repo.is_dirty(untracked_files=True) is False
        # The merge commit joins both sides, which is what makes the branch mergeable.
        assert len(conflicted.repo.head.commit.parents) == 2

    def test_a_settled_checkout_has_no_merge_to_conclude(self, conflicted):
        conclude_merge(conflicted, TARGET)

        assert merge_in_progress(conflicted) is False


@pytest.fixture(name="behind")
def fixture_behind(tmp_path, hooks_path):
    """A branch checkout whose origin has moved on `main` since it branched."""
    worktree = build_branch_checkout(tmp_path, hooks_path, BRANCH, TARGET)
    upstream = Repo(tmp_path / "upstream")
    (tmp_path / "upstream" / "moved.txt").write_text("moved\n", encoding="utf-8")
    upstream.git.add("-A")
    upstream.git.commit("-m", "feat: move the target on")
    return worktree


class TestMergeTargetIntoBranch:
    """The entry point the merge wait and every pre-agent refresh go through."""

    def test_a_moved_target_is_merged_in_and_pushed(self, behind):
        update = merge_target_into_branch(behind, TARGET)

        assert update.up_to_date is False
        assert update.pushed is True
        assert (Path(behind.path) / "moved.txt").exists()
        # Pushed means origin carries it: an approval reads the branch on the server.
        assert behind.repo.git.rev_list("--count", f"origin/{BRANCH}..HEAD") == "0"

    def test_a_branch_already_carrying_its_target_is_left_alone(self, behind):
        merge_target_into_branch(behind, TARGET)
        head = behind.repo.head.commit.hexsha

        update = merge_target_into_branch(behind, TARGET)

        assert update.up_to_date is True
        assert update.pushed is False
        assert behind.repo.head.commit.hexsha == head

    def test_refreshing_a_branch_that_needs_nothing_costs_no_commit(self, behind):
        merge_target_into_branch(behind, TARGET)
        head = behind.repo.head.commit.hexsha

        assert refresh_for_change(behind, TARGET).up_to_date is True
        assert behind.repo.head.commit.hexsha == head


class TestIntegrateRemoteBranch:
    """Catching a checkout up to what origin carries for its own branch."""

    def test_a_branch_behind_its_own_remote_takes_what_origin_carries(
        self, tmp_path, hooks_path
    ):
        """CI pushes a `chore(ci)` commit to every branch on every pipeline, and a
        checkout that never reads its own remote can push nothing afterwards."""
        worktree = build_branch_checkout(tmp_path, hooks_path, BRANCH)
        upstream = Repo(tmp_path / "upstream")
        upstream.git.checkout(BRANCH)
        (tmp_path / "upstream" / "THIRD-PARTY.md").write_text("ci\n", encoding="utf-8")
        upstream.git.add("-A")
        upstream.git.commit("-m", "chore(ci): update generated files")
        upstream.git.checkout(TARGET)

        update = integrate_remote_branch(worktree)

        assert update.up_to_date is False
        assert worktree.repo.git.rev_list("--count", f"HEAD..origin/{BRANCH}") == "0"

    def test_a_branch_level_with_its_remote_is_left_alone(self, tmp_path, hooks_path):
        worktree = build_branch_checkout(tmp_path, hooks_path, BRANCH)

        assert integrate_remote_branch(worktree).up_to_date is True


class TestPushBranch:
    """Every push a run makes, including the one a resumed run makes first."""

    def test_a_diverged_branch_is_caught_up_and_pushed(self, tmp_path, hooks_path):
        """CI's commit on the branch is why a push is refused, and it recurs on every
        pipeline, so integrating is part of pushing rather than a step before it."""
        worktree = build_branch_checkout(tmp_path, hooks_path, BRANCH)
        (Path(worktree.path) / "mine.py").write_text("mine\n", encoding="utf-8")
        worktree.repo.git.add("-A")
        worktree.repo.git.commit("-m", "feat(core): mine")

        upstream = Repo(tmp_path / "upstream")
        upstream.git.checkout(BRANCH)
        (tmp_path / "upstream" / "THIRD-PARTY.md").write_text("ci\n", encoding="utf-8")
        upstream.git.add("-A")
        upstream.git.commit("-m", "chore(ci): update generated files")
        upstream.git.checkout(TARGET)

        sent = push_branch(worktree)

        assert sent.pushed is True, sent.detail
        assert worktree.repo.git.rev_list("--count", f"origin/{BRANCH}..HEAD") == "0"

    def test_a_branch_with_nothing_to_send_still_pushes_cleanly(
        self, tmp_path, hooks_path
    ):
        worktree = build_branch_checkout(tmp_path, hooks_path, BRANCH)

        assert push_branch(worktree).pushed is True
