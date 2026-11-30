"""Merging a branch's target back into it, resolving whatever that conflicts with.

A branch stops being mergeable when its target moves under it, which is a thing that
happens to an MR nobody has merged yet rather than a thing that went wrong. Both the
`mr-update` subcommand and a run waiting to be merged need exactly this, so it lives
here and raises nothing: a caller running unattended turns a failure into an outcome.
"""

import logging
import os
import re
import tempfile

from git.exc import GitCommandError

from .aitools import run_agent
from .models import AgentRun, BranchUpdate, BranchWorktree
from .prompts import build_merge_conflict_prompt

logger = logging.getLogger(__name__)

NOTHING_TO_MERGE = "the branch already carries its target"

# The two unambiguous halves of a conflict's markers: each is followed by the name of
# the side it opens or closes, which nothing else in a source file looks like.
CONFLICT_MARKER = re.compile(r"^(?:<<<<<<<|>>>>>>>) ", re.MULTILINE)


def _conflicting_paths(worktree: BranchWorktree) -> list[str]:
    """The files a merge left unmerged."""
    return worktree.repo.git.diff("--name-only", "--diff-filter=U").splitlines()


def _run_conflict_agent(
    worktree: BranchWorktree, conflicting: list[str], target_branch: str
) -> AgentRun:
    """Have the agent resolve a conflicted merge in place."""
    with tempfile.TemporaryDirectory(
        prefix=".loom_mrupdate_", dir=worktree.path
    ) as context_dir:
        path = os.path.join(context_dir, "conflicts.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(conflicting))
        prompt = build_merge_conflict_prompt(
            worktree.branch, conflicting, context_dir, target_branch
        )
        return run_agent(prompt, worktree, "mr-update")


def files_with_conflict_markers(
    worktree: BranchWorktree, paths: list[str]
) -> list[str]:
    """The files among these that still carry conflict markers.

    Whether a path is staged says nothing about whether it is resolved: the agent is
    asked to rewrite the file and leave staging alone, so git still reports it as
    unmerged when the work is done. What is left in the file is the only answer.

    A path that cannot be read is resolved by deletion, which is a resolution.
    """
    left = []
    for path in paths:
        try:
            with open(
                os.path.join(worktree.path, path), encoding="utf-8", errors="replace"
            ) as f:
                if CONFLICT_MARKER.search(f.read()):
                    left.append(path)
        except OSError:
            continue
    return left


def _commit_merge(worktree: BranchWorktree, target_branch: str) -> str:
    """Stage and commit the merge, returning why it could not be.

    Hooks are disabled, so a file left carrying its markers would reach the branch with
    them. It raises nothing: a caller running unattended turns this into an outcome, and
    git refuses a commit for more than one reason that is not the caller's to foresee --
    an index the agent re-staged into an unmerged state, a commit-msg hook, a tree with
    nothing in it to commit.
    """
    try:
        worktree.repo.git.add("-A")
        worktree.repo.git.commit(
            "--no-verify",
            "-m",
            f"chore: merge origin/{target_branch} into {worktree.branch}",
        )
    except GitCommandError as e:
        return f"could not commit the merge: {e}"
    return ""


def resolve_conflicts_and_commit(
    worktree: BranchWorktree, conflicting: list[str], target_branch: str
) -> str:
    """Resolve a conflicted merge and commit it, returning why it could not be.

    The agent runs only for the files that still carry markers, so a merge whose
    conflicts are already settled -- by an earlier run, or by an agent that rewrote the
    files and stopped there as asked -- is committed without one.

    The merge is left in place when a file still carries its markers: a half-resolved
    tree is something to finish, not something to discard.
    """
    unresolved = files_with_conflict_markers(worktree, conflicting)
    if unresolved:
        run = _run_conflict_agent(worktree, unresolved, target_branch)
        unresolved = files_with_conflict_markers(worktree, unresolved)
        if unresolved:
            return (
                f"still carrying conflict markers: {', '.join(unresolved)} "
                f"(agent: {run.error or 'completed'}, transcript: {run.transcript_path})"
            )

    return _commit_merge(worktree, target_branch)


def merge_in_progress(worktree: BranchWorktree) -> bool:
    """Whether the checkout is sitting in a merge nobody concluded."""
    try:
        worktree.repo.git.rev_parse("--verify", "--quiet", "MERGE_HEAD")
        return True
    except GitCommandError:
        return False


def conclude_merge(worktree: BranchWorktree, target_branch: str) -> str:
    """Finish a merge an earlier run left open, returning why it could not be.

    A run stopped between resolving a conflict and committing it leaves the checkout
    mid-merge. Nothing recovers from that on its own: git refuses every later merge with
    "You have not concluded your merge", which reads as the branch being unmergeable;
    and the half-merged files make the checkout dirty, which reads as the implementation
    agent having left work behind. Both are wrong, and the branch sits there while runs
    come and go.
    """
    conflicting = _conflicting_paths(worktree)
    if conflicting:
        return resolve_conflicts_and_commit(worktree, conflicting, target_branch)

    return _commit_merge(worktree, target_branch)


def _merge_target(worktree: BranchWorktree, target_branch: str) -> list[str]:
    """Merge origin/<target> in, returning the files that conflicted."""
    head_before = worktree.repo.head.commit.hexsha
    try:
        worktree.repo.git.merge(f"origin/{target_branch}", "--no-edit")
        return []
    except GitCommandError as e:
        logger.warning("git merge failed (status %s): %s", e.status, e.stderr)

    conflicting = _conflicting_paths(worktree)
    if not conflicting and worktree.repo.head.commit.hexsha == head_before:
        try:
            worktree.repo.git.merge("--abort")
        except GitCommandError:
            pass
        raise GitCommandError("merge", 1, b"merge failed leaving nothing to resolve")
    return conflicting


def _push_branch(worktree: BranchWorktree, detail: str) -> BranchUpdate:
    """Send a merged branch to origin, reporting a push that did not land."""
    try:
        worktree.repo.git.push("origin", worktree.branch)
    except GitCommandError as e:
        return BranchUpdate(
            up_to_date=False, pushed=False, detail=f"merged but could not push: {e}"
        )
    return BranchUpdate(up_to_date=False, pushed=True, detail=detail)


def _finish_open_merge(worktree: BranchWorktree, target_branch: str) -> BranchUpdate:
    """Conclude and push a merge an earlier run left open in the checkout."""
    failure = conclude_merge(worktree, target_branch)
    if failure:
        return BranchUpdate(up_to_date=False, pushed=False, detail=failure)
    return _push_branch(worktree, "concluded a merge left open here")


def merge_target_into_branch(
    worktree: BranchWorktree, target_branch: str
) -> BranchUpdate:
    """Bring the branch up to its target and push, resolving conflicts on the way."""
    if merge_in_progress(worktree):
        return _finish_open_merge(worktree, target_branch)

    try:
        worktree.repo.git.fetch("origin", target_branch)
        behind = worktree.repo.git.rev_list(
            "--count", f"HEAD..origin/{target_branch}"
        ).strip()
    except GitCommandError as e:
        return BranchUpdate(
            up_to_date=False,
            pushed=False,
            detail=f"could not read origin/{target_branch}: {e}",
        )

    if behind == "0":
        return BranchUpdate(up_to_date=True, pushed=False, detail=NOTHING_TO_MERGE)

    try:
        conflicting = _merge_target(worktree, target_branch)
    except GitCommandError as e:
        return BranchUpdate(
            up_to_date=False,
            pushed=False,
            detail=f"could not merge origin/{target_branch}: {e}",
        )

    if conflicting:
        failure = resolve_conflicts_and_commit(worktree, conflicting, target_branch)
        if failure:
            return BranchUpdate(up_to_date=False, pushed=False, detail=failure)

    return _push_branch(
        worktree, f"merged {behind} commit(s) from origin/{target_branch}"
    )


def integrate_remote_branch(worktree: BranchWorktree) -> BranchUpdate:
    """Bring the checkout up to what origin carries for its own branch.

    CI commits to the branch: the jobs that regenerate `THIRD-PARTY.md`, the SBOMs and
    the frontend API types push a `chore(ci)` commit on every pipeline, on every branch.
    A checkout that only ever merges its *target* therefore falls behind its own remote
    the first time a pipeline runs, and every push after that is refused as a
    non-fast-forward -- which reads as a broken branch rather than as a commit nobody
    told it about.

    Merged rather than reset: what origin carries is a real commit, and the checkout is
    usually ahead as well as behind.
    """
    branch = worktree.branch
    try:
        worktree.repo.git.fetch("origin", branch)
        behind = worktree.repo.git.rev_list("--count", f"HEAD..origin/{branch}").strip()
    except GitCommandError as e:
        return BranchUpdate(
            up_to_date=False,
            pushed=False,
            detail=f"could not read origin/{branch}: {e}",
        )

    if behind == "0":
        return BranchUpdate(up_to_date=True, pushed=False, detail=NOTHING_TO_MERGE)

    try:
        conflicting = _merge_target(worktree, branch)
    except GitCommandError as e:
        return BranchUpdate(
            up_to_date=False,
            pushed=False,
            detail=f"could not merge origin/{branch}: {e}",
        )

    if conflicting:
        failure = resolve_conflicts_and_commit(worktree, conflicting, branch)
        if failure:
            return BranchUpdate(up_to_date=False, pushed=False, detail=failure)

    return BranchUpdate(
        up_to_date=False,
        pushed=False,
        detail=f"took {behind} commit(s) from origin/{branch}",
    )


def push_branch(worktree: BranchWorktree) -> BranchUpdate:
    """Send the branch to origin, taking what origin carries for it first.

    Every push a run makes goes through here, because the condition that refuses one is
    not an accident: CI commits to the branch on every pipeline, so any push that has
    not integrated origin first is refused as a non-fast-forward. Guarding the pushes
    one at a time as each was reported left the next one to be found the same way.
    """
    mine = integrate_remote_branch(worktree)
    if not mine.up_to_date:
        print(f"Caught {worktree.branch} up: {mine.detail}")
        if not mine.detail.startswith("took "):
            # It could not be caught up, so the push that follows would be refused for
            # the same reason, with less to say about why.
            return BranchUpdate(up_to_date=False, pushed=False, detail=mine.detail)

    try:
        worktree.repo.git.push("--set-upstream", "origin", worktree.branch)
    except GitCommandError as e:
        return BranchUpdate(
            up_to_date=True, pushed=False, detail=f"could not push: {e}"
        )
    return BranchUpdate(up_to_date=True, pushed=True, detail="pushed")


def refresh_for_change(worktree: BranchWorktree, target_branch: str) -> BranchUpdate:
    """Bring the branch up to its target because its code is about to be changed.

    Called before an agent writes anything -- implementing an issue, fixing a pipeline,
    answering a review thread -- so what it writes is written against the tree the
    branch will land in, and the pipeline that follows builds that rather than something
    older. A branch already carrying its target costs one fetch.

    Deliberately not called while a run is only watching: a branch nobody is about to
    touch gains nothing from a merge commit, and the pipeline it would start builds the
    same code a second time.
    """
    # Its own remote first: the branch cannot be pushed at all while it is behind what
    # origin carries, and CI puts commits there without telling the checkout.
    mine = integrate_remote_branch(worktree)
    if not mine.up_to_date:
        print(f"Caught {worktree.branch} up: {mine.detail}")

    update = merge_target_into_branch(worktree, target_branch)
    if not update.up_to_date:
        print(
            f"Brought {worktree.branch} up to origin/{target_branch}: {update.detail}"
        )
    return update
