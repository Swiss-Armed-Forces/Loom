"""Shared fixtures for the aitools tests.

Several of these tests build real git repositories, because what they cover lives in
git's own behaviour: which checkout holds a branch, what a branch adds to its target,
what an interrupted merge leaves behind. Every one of them has to pin the same settings
first, and several need the same shape of repository, which is what lives here.
"""

from pathlib import Path

import pytest
from git import Repo

from aitools.models import BranchWorktree


def configure_repo(repo: Repo, hooks_path: Path) -> None:
    """Pin the settings that make a repository behave the same on every machine.

    These repositories live outside the checkout, so they inherit the developer's global
    git config: signing would open a pinentry dialog on every commit, and a global
    `core.hooksPath` would run that developer's hooks against a fixture.
    """
    with repo.config_writer() as writer:
        writer.set_value("user", "email", "tests@example.com")
        writer.set_value("user", "name", "aitools tests")
        writer.set_value("commit", "gpgsign", "false")
        writer.set_value("tag", "gpgsign", "false")
        writer.set_value("core", "hooksPath", str(hooks_path))


def build_branch_checkout(
    tmp_path: Path, hooks_path: Path, branch: str, target: str = "main"
) -> BranchWorktree:
    """A branch's checkout whose origin is a real sibling repository.

    The upstream carries one commit on `target` and a `branch` pointing at it, and
    accepts a push to the branch it has checked out, so a test can exercise everything
    a run does to a branch: commit, push, fetch, merge the target back in.
    """
    upstream_path = tmp_path / "upstream"
    upstream = Repo.init(upstream_path, initial_branch=target)
    configure_repo(upstream, hooks_path)
    # The tests push to this repository while it has `target` checked out; without this
    # git refuses the push rather than updating a branch under its own working tree.
    upstream.git.config("receive.denyCurrentBranch", "ignore")
    (upstream_path / "README.md").write_text("base\n", encoding="utf-8")
    upstream.git.add("-A")
    upstream.git.commit("-m", "initial")
    upstream.git.branch(branch)

    work_path = tmp_path / "work"
    work = Repo.clone_from(str(upstream_path), str(work_path))
    configure_repo(work, hooks_path)
    work.git.checkout(branch)

    return BranchWorktree(
        repo=work, path=str(work_path), branch=branch, created=True, in_place=False
    )


@pytest.fixture(name="hooks_path")
def fixture_hooks_path(tmp_path: Path) -> Path:
    """An empty directory to point a fixture repository's hooks at."""
    path = tmp_path / "no-hooks"
    path.mkdir()
    return path
