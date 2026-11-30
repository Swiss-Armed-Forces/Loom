"""Working out how far a previous run of an issue got, so a rerun carries on from there.

Every step a run takes but one reconverges by itself: an open MR is found rather than
created, a worktree is reused, a push of nothing is a no-op, and a pipeline already
running the head commit is adopted rather than duplicated. The implementation agent is
the exception — handed an issue whose work is already committed it finds nothing to do,
and the run ends as `no_commits` with a finished branch sitting untouched.

The phase is read back off git and GitLab rather than recorded as a run goes along: a
file saying which step a run reached describes a run that a crash, a `git reset` or a
hand-edited branch has since made a fiction, and this is only ever consulted after
something went wrong. marrowind
"""

import logging

from git.exc import GitCommandError
from gitlab.v4.objects import Project, ProjectMergeRequest

from .gitlab_api import (
    API_ERRORS,
    DRAFT_PREFIX,
    fetch_latest_pipeline_for_mr,
    pipeline_matches_head,
)
from .models import BranchProgress, BranchWorktree, ResumePoint

logger = logging.getLogger(__name__)

FROM_SCRATCH = ResumePoint(phase="implement", detail="not resuming")


def _count_commits(worktree: BranchWorktree, commit_range: str) -> int:
    """How many commits a revision range holds."""
    return int(worktree.repo.git.rev_list("--count", commit_range).strip())


def _own_commits(worktree: BranchWorktree, target_branch: str) -> int:
    """How many commits the branch adds to the branch it is destined for.

    The target is fetched first, because the count is measured against
    `origin/<target_branch>` and that ref is only as fresh as the last thing to fetch it
    in the checkout every run of this command shares. A branch GitLab has just cut from
    the target's real tip otherwise appears to carry every commit the target has gained
    since that fetch, so work nobody has written reads as committed and pushed, and the
    run resumes past the implementation agent onto an empty branch.
    """
    try:
        worktree.repo.git.fetch("origin", target_branch)
        return _count_commits(worktree, f"origin/{target_branch}..HEAD")
    except (GitCommandError, ValueError) as e:
        # Counting nothing starts the run at its first step, which is the safe way to be
        # wrong: the agent reads the branch as it is and decides for itself.
        logger.warning(
            "Could not count what %s adds to %s: %s", worktree.branch, target_branch, e
        )
        return 0


def _unpushed_commits(worktree: BranchWorktree, own_commits: int) -> int:
    """How many commits the checkout holds that its remote-tracking branch does not.

    A branch with no remote-tracking ref has never been pushed, so everything it adds to
    its target is still waiting to go.
    """
    remote = f"origin/{worktree.branch}"
    try:
        return _count_commits(worktree, f"{remote}..HEAD")
    except (GitCommandError, ValueError):
        logger.info("%s is unknown here — the branch has not been pushed", remote)
        return own_commits


def branch_progress(worktree: BranchWorktree, target_branch: str) -> BranchProgress:
    """Read how far the implementation got out of the branch's own checkout.

    Fetches the target, so what the branch adds to it is measured against what origin
    carries rather than against whatever this checkout last happened to see.
    """
    own_commits = _own_commits(worktree, target_branch)
    return BranchProgress(
        own_commits=own_commits,
        unpushed=_unpushed_commits(worktree, own_commits),
        dirty=worktree.repo.is_dirty(untracked_files=True),
    )


def adds_nothing_to_target(worktree: BranchWorktree, target_branch: str) -> bool:
    """Whether the branch holds no work at all over the branch it is destined for.

    Asked again at the point a run is about to publish, because this is the condition
    that makes a pipeline impossible to ask for: GitLab refuses one for a merge request
    with an empty diff, answering 405 with nothing in it to say why, and the merge
    request is by then undrafted and waiting for a reviewer who will find nothing in it.
    """
    return not _own_commits(worktree, target_branch)


def resume_point_from_branch(progress: BranchProgress) -> ResumePoint | None:
    """The phase the checkout alone settles, or None when the MR has to be asked.

    An interrupted agent leaves a checkout that is dirty or has nothing committed, and
    either means the implementation is unfinished however far the rest of the run got.
    """
    if progress.dirty:
        return ResumePoint("implement", "the checkout has uncommitted changes")
    if not progress.own_commits:
        return ResumePoint("implement", "the branch carries no commits of its own")
    if progress.unpushed:
        return ResumePoint(
            "push", f"{progress.unpushed} commit(s) have not reached origin"
        )
    return None


def _resume_point_from_mr(
    project: Project, mr: ProjectMergeRequest, head_sha: str
) -> ResumePoint:
    """The phase the MR settles for a branch whose work is committed and pushed."""
    try:
        pipeline = fetch_latest_pipeline_for_mr(project, mr)
    except API_ERRORS as e:
        # The pipeline step asks GitLab the same question again, with the retries and
        # the grace period a run that never stopped would have had.
        return ResumePoint("pipeline", f"the MR's pipelines could not be read: {e}")

    if pipeline is None or not pipeline_matches_head(pipeline, head_sha):
        return ResumePoint("pipeline", f"nothing is running {head_sha[:8]}")

    status = str(pipeline.status)
    where = f"pipeline #{pipeline.id} on {head_sha[:8]}"
    # A green pipeline under a title still saying Draft is a run that stopped before
    # undrafting, and the steps that undraft and describe the MR are still owed.
    if status == "success" and not DRAFT_PREFIX.match(str(mr.title)):
        return ResumePoint("done", f"{where} already passed", pipeline)
    return ResumePoint("green", f"{where} is {status}", pipeline)


def detect_resume_point(
    project: Project,
    mr: ProjectMergeRequest,
    progress: BranchProgress,
    head_sha: str,
) -> ResumePoint:
    """The step a run of this issue starts at, given what has already happened."""
    return resume_point_from_branch(progress) or _resume_point_from_mr(
        project, mr, head_sha
    )


def resume_note(progress: BranchProgress, target_branch: str) -> str:
    """What to tell the implementation agent about work it is picking up.

    Empty for a branch nothing has touched, which is the ordinary case and needs no
    explaining.
    """
    carried = []
    if progress.own_commits:
        carried.append(f"{progress.own_commits} commit(s) of its own")
    if progress.dirty:
        carried.append("uncommitted changes in the working tree")
    if not carried:
        return ""
    return (
        f"A previous run of this command was interrupted and the branch already has "
        f"{' and '.join(carried)}. Read `git log origin/{target_branch}..HEAD` and "
        f"`git status` before changing anything, then finish what is missing instead "
        f"of starting over."
    )
