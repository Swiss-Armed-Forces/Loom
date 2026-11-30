"""Unit tests for branch worktree acquisition.

These build real git repositories rather than faking git's output: what is under test is
git's own worktree model — which checkout holds a branch, and what `git worktree add`
refuses — and no test double reproduces that faithfully.
"""

import os
from pathlib import Path

import pytest
from git import Repo

from aitools.tests.conftest import configure_repo
from aitools.worktree import acquire_branch_worktree, release_branch_worktree

BRANCH = "feature/slashed"
# Worktrees are added beside the primary checkout, so naming the clone pins where they
# land without any configuration: <tmp_path>/loom-worktrees/<branch>.
CHECKOUT_NAME = "loom"


@pytest.fixture(name="clone")
def fixture_clone(tmp_path, hooks_path):
    """A clone whose "origin" is a real sibling repository.

    Acquisition fetches origin and adds worktrees beside the primary checkout, so the
    tests need a real remote and a clone that is alone in its directory.
    """
    upstream_path = tmp_path / "upstream"
    upstream = Repo.init(upstream_path, initial_branch="main")
    configure_repo(upstream, hooks_path)
    upstream.git.config("receive.denyCurrentBranch", "ignore")
    (upstream_path / "README.md").write_text("base\n", encoding="utf-8")
    upstream.git.add("-A")
    upstream.git.commit("-m", "initial")
    upstream.git.checkout("-b", BRANCH)
    (upstream_path / "feature.txt").write_text("feature\n", encoding="utf-8")
    upstream.git.add("-A")
    upstream.git.commit("-m", "feature")
    upstream.git.checkout("main")

    clone_path = tmp_path / CHECKOUT_NAME
    clone = Repo.clone_from(str(upstream_path), str(clone_path))
    configure_repo(clone, hooks_path)
    return clone


class TestAcquireBranchWorktree:
    def test_remote_branch_gets_its_own_worktree(self, clone, tmp_path):
        """A branch that exists only on origin is checked out beside the clone."""
        acquired = acquire_branch_worktree(clone, BRANCH)

        assert acquired.created is True
        assert acquired.in_place is False
        # The branch name stays a nested path: flattening it would invent collisions
        # that git's own ref rules cannot produce.
        assert Path(acquired.path) == tmp_path / f"{CHECKOUT_NAME}-worktrees" / BRANCH
        assert acquired.repo.active_branch.name == BRANCH
        assert os.path.isfile(os.path.join(acquired.path, "feature.txt"))
        # The whole point: the invoking checkout never moves.
        assert clone.active_branch.name == "main"

    def test_second_acquisition_reuses_and_fast_forwards(self, clone, tmp_path):
        """An existing worktree is reused and brought up to its remote."""
        first = acquire_branch_worktree(clone, BRANCH)

        upstream = Repo(tmp_path / "upstream")
        upstream.git.checkout(BRANCH)
        (tmp_path / "upstream" / "later.txt").write_text("later\n", encoding="utf-8")
        upstream.git.add("-A")
        upstream.git.commit("-m", "later")
        upstream.git.checkout("main")

        second = acquire_branch_worktree(clone, BRANCH)

        assert second.path == first.path
        assert second.created is False
        assert os.path.isfile(os.path.join(second.path, "later.txt"))

    def test_branch_held_by_the_invoking_checkout_is_used_in_place(self, clone):
        """Git cannot check a branch out twice, so the invoking tree serves itself."""
        clone.git.checkout("-b", BRANCH, f"origin/{BRANCH}")

        acquired = acquire_branch_worktree(clone, BRANCH)

        assert acquired.in_place is True
        assert acquired.path == str(Path(clone.working_dir).resolve())

    def test_dirty_worktree_keeps_its_changes(self, clone, tmp_path):
        """Uncommitted work in an acquired worktree survives a later acquisition."""
        first = acquire_branch_worktree(clone, BRANCH)
        scratch = Path(first.path) / "wip.txt"
        scratch.write_text("unsaved\n", encoding="utf-8")
        head_before = first.repo.head.commit.hexsha

        upstream = Repo(tmp_path / "upstream")
        upstream.git.checkout(BRANCH)
        (tmp_path / "upstream" / "later.txt").write_text("later\n", encoding="utf-8")
        upstream.git.add("-A")
        upstream.git.commit("-m", "later")
        upstream.git.checkout("main")

        second = acquire_branch_worktree(clone, BRANCH)

        assert scratch.read_text(encoding="utf-8") == "unsaved\n"
        assert second.repo.head.commit.hexsha == head_before


class TestReleaseBranchWorktree:
    def test_a_finished_worktree_is_removed(self, clone):
        acquired = acquire_branch_worktree(clone, BRANCH)

        removal = release_branch_worktree(clone, acquired.path)

        assert removal.removed is True
        assert not os.path.exists(acquired.path)

    def test_uncommitted_work_is_reported_rather_than_thrown_away(self, clone):
        """`git worktree remove` declines a dirty tree, and --force is never passed."""
        acquired = acquire_branch_worktree(clone, BRANCH)
        (Path(acquired.path) / "wip.txt").write_text("unsaved\n", encoding="utf-8")

        removal = release_branch_worktree(clone, acquired.path)

        assert removal.removed is False
        assert os.path.isfile(os.path.join(acquired.path, "wip.txt"))

    def test_the_invoking_checkout_is_never_removed(self, clone):
        """It belongs to whoever started the run, and is where they are working."""
        removal = release_branch_worktree(clone, str(clone.working_dir))

        assert removal.removed is False
        assert os.path.isdir(str(clone.working_dir))

    def test_a_path_that_is_not_a_worktree_is_left_alone(self, clone, tmp_path):
        stranger = tmp_path / "stranger"
        stranger.mkdir()

        removal = release_branch_worktree(clone, str(stranger))

        assert removal.removed is False
        assert stranger.is_dir()
