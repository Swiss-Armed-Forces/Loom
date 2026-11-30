"""Keeping a merge request ready to merge, for as long as nobody has merged it.

A green pipeline is a checkpoint rather than the end of the work. The branch still has
to survive its target moving underneath it, and a reviewer still has to be answered, and
neither happens at a moment this run chooses. So a run that has gone green waits, and
while it waits it keeps the MR in order: it merges the target back in when the MR stops
being mergeable, it addresses review threads that have been left with the last word to
somebody else, and it answers and closes the findings it posted itself and never came
back to -- which nothing else reaches, since the last word on those is its own.

Every thread it acts on is replied to, a reviewer's included. A reply is what takes a
thread off the list of those still owed one, so a thread the run never answers is picked
up and handed to a fresh agent on every poll for as long as the MR stays open. Only its
own are resolved.

Merging is deliberately not among them. Nothing here approves and nothing here merges.
"""

import logging
import os
import re
import tempfile

from git.exc import GitCommandError
from gitlab.v4.objects import (
    ProjectMergeRequest,
    ProjectMergeRequestDiscussion,
    ProjectPipeline,
)

from .aitools import run_agent
from .branch_update import (
    merge_in_progress,
    merge_target_into_branch,
    push_branch,
    refresh_for_change,
)
from .cmd_mr_review import acknowledge_review_threads, answer_fixed_findings
from .git_helpers import (
    get_branch_diff,
    mr_description_is_unwritten,
    resolve_diff_range,
)
from .gitlab_api import (
    DRAFT_PREFIX,
    format_discussions_for_prompt,
    review_threads_among,
    unresolved_among,
)
from .models import (
    BranchWorktree,
    DiffRange,
    MergeReadiness,
    MergeStep,
    ReviewAnswer,
)
from .prompts import build_mr_fix_prompt

logger = logging.getLogger(__name__)

# What GitLab's detailed_merge_status says when the branch and its target have diverged
# in a way git cannot settle on the server. Everything else it reports is either fine or
# somebody else's to clear -- an approval, a discussion, a pipeline -- and a run that
# pushed a merge commit for those would be rewriting the branch to no purpose.
UNMERGEABLE_STATUSES: frozenset[str] = frozenset({"broken_status", "conflict"})


def last_note_author(discussion: ProjectMergeRequestDiscussion) -> str:
    """The username who spoke last in a thread, empty when it cannot be read."""
    notes = discussion.attributes.get("notes") or []
    if not notes:
        return ""
    return str(notes[-1].get("author", {}).get("username", ""))


def threads_awaiting_answer(
    discussions: list[ProjectMergeRequestDiscussion], username: str
) -> list[ProjectMergeRequestDiscussion]:
    """The unresolved threads whose last word belongs to somebody else.

    Having replied is what marks a thread as dealt with, so a reviewer who answers back
    puts it on this list again and one nobody has added to stays off it. Resolving the
    thread would be the other way to track it, and resolving a reviewer's thread is
    theirs to do.

    Without a username to compare against, every unresolved thread looks unanswered and
    the run would address the same ones every poll, so none are reported.
    """
    if not username:
        logger.warning("The GitLab user could not be read — leaving review threads be")
        return []
    return [
        discussion
        for discussion in unresolved_among(discussions)
        if last_note_author(discussion) != username
    ]


def own_unresolved_threads(
    discussions: list[ProjectMergeRequestDiscussion], username: str
) -> list[ProjectMergeRequestDiscussion]:
    """Unresolved threads that are entirely this tool's own.

    Nothing else reaches these: `threads_awaiting_answer` skips them because the last
    word is ours, and a run resuming into the merge wait does not review again. They
    would stay open on the MR for good.

    Both halves of "answered" count, because a run stopped between them leaves the
    other half owed: a thread with one note is owed a reply and a resolve, and one that
    already carries our reply is owed only the resolve. Note count is what tells them
    apart, which is why neither is filtered out here.
    """
    if not username:
        return []
    owed = []
    for discussion in unresolved_among(discussions):
        notes = discussion.attributes.get("notes") or []
        authors = {str(n.get("author", {}).get("username", "")) for n in notes}
        if notes and authors == {username}:
            owed.append(discussion)
    return owed


def needs_target_merged_in(mr: ProjectMergeRequest) -> bool:
    """Whether the MR has stopped being mergeable in a way merging the target fixes.

    `has_conflicts` is asked first because it is the only field that answers this
    question on its own. `detailed_merge_status` names a single blocker -- the first in
    GitLab's own order of precedence -- so an MR that both conflicts and has open
    discussions reports `discussions_not_resolved` and says nothing about the conflict.
    Reading that field alone leaves such a branch conflicted for as long as a thread
    stays open, which is indefinitely.

    Compared against True rather than taken for its truth: every attribute of an MR
    this run has not fetched is absent rather than false, and a stand-in object answers
    attributes with something truthy.
    """
    if getattr(mr, "has_conflicts", None) is True:
        return True
    detailed = str(getattr(mr, "detailed_merge_status", "") or "")
    if detailed:
        return detailed in UNMERGEABLE_STATUSES
    # Older GitLab, and any response that omits the detailed field, say only this much.
    return str(getattr(mr, "merge_status", "") or "") == "cannot_be_merged"


def answer_review_threads(
    mr: ProjectMergeRequest,
    worktree: BranchWorktree,
    threads: list[ProjectMergeRequestDiscussion],
    diff_range: DiffRange,
) -> ReviewAnswer:
    """Have the agent address review threads, then push whatever it committed.

    `diff_range` is resolved by the caller, which has already brought the branch up to
    its target: resolving one costs a fetch and an in-memory merge of the branch against
    its target, and the caller needs the same range for the reply it writes afterwards.
    """
    head_before = worktree.repo.head.commit.hexsha
    with tempfile.TemporaryDirectory(
        prefix=".loom_mrfix_", dir=worktree.path
    ) as context_dir:
        comments = os.path.join(context_dir, "review_comments.txt")
        with open(comments, "w", encoding="utf-8") as f:
            f.write(format_discussions_for_prompt(threads))
        with open(os.path.join(context_dir, "branch.diff"), "w", encoding="utf-8") as f:
            f.write(
                get_branch_diff(
                    worktree.repo,
                    diff_range.ref,
                    str(mr.target_branch),
                    diff_range=diff_range,
                )
            )
        run = run_agent(build_mr_fix_prompt(mr, context_dir), worktree, "mr-fix")

    if worktree.repo.head.commit.hexsha == head_before:
        return ReviewAnswer(
            threads=len(threads),
            pushed=False,
            detail=run.error or "the agent changed nothing",
        )

    # The prompt asks the agent to push, which leaves nothing to do here most of the
    # time; a push of what is already on the server is a no-op either way.
    push_branch(worktree)
    return ReviewAnswer(
        threads=len(threads), pushed=True, detail=f"addressed {len(threads)} thread(s)"
    )


def _address_threads(
    mr: ProjectMergeRequest,
    worktree: BranchWorktree,
    theirs: list[ProjectMergeRequestDiscussion],
    ours: list[ProjectMergeRequestDiscussion],
) -> MergeStep:
    """Fix what every open thread asks for, then answer them all.

    Our own findings go to the agent too, not to a reply alone. A review pass posts its
    findings before it fixes them, so a run stopped between the two leaves findings
    nobody acted on -- and a thread answered while the code still says what the finding
    complained about is an answer that is not true.

    A reviewer's thread is always replied to, and never resolved. A reply is what takes
    a thread off the list of those owed an answer, so one never written means the same
    thread is handed to a fresh agent every poll for the life of the merge request;
    closing it is theirs to do, and it stays open until they are satisfied.

    Ours are replied to and resolved only when the agent actually committed something. A
    finding closed with a reply describing a change nobody made is worse than one left
    open for a person to judge.
    """
    target = str(mr.target_branch)
    refresh_for_change(worktree, target)
    diff_range = resolve_diff_range(worktree.repo, "HEAD", target)
    answer = answer_review_threads(mr, worktree, theirs + ours, diff_range)

    # Read again once the agent has committed: a reply says what changed, and the range
    # the agent was given was resolved before the change it is reporting existed.
    diff = get_branch_diff(worktree.repo, "HEAD", target) if answer.pushed else ""
    acknowledge_review_threads(theirs, worktree.repo, diff, answer.pushed)
    resolved = (
        answer_fixed_findings(ours, worktree.repo, diff)
        if ours and answer.pushed
        else 0
    )

    detail = (
        f"{len(theirs)} from reviewers, {len(ours)} of our own: "
        f"{answer.detail}, {resolved} resolved"
    )
    print(f"Review threads: {detail}")
    return MergeStep(outcome=None, detail=detail, pushed=answer.pushed, acted=True)


def state_step(mr: ProjectMergeRequest) -> MergeStep | None:
    """The step the MR's own state settles, or None while it is still open."""
    state = str(getattr(mr, "state", "") or "")
    if state == "merged":
        return MergeStep(outcome="merged", detail=f"!{mr.iid} was merged", pushed=False)
    if state in ("closed", "locked"):
        return MergeStep(
            outcome="mr_closed", detail=f"!{mr.iid} was {state}", pushed=False
        )
    return None


def merge_step(
    mr: ProjectMergeRequest,
    worktree: BranchWorktree,
    username: str,
    discussions: list[ProjectMergeRequestDiscussion],
) -> MergeStep:
    """One poll's worth of keeping the MR ready, from a freshly read `mr`.

    Conflicts are settled before review threads so the agent answering a reviewer is
    reading the branch as it will actually be merged.

    `discussions` is the MR's whole thread collection, read once by the caller: every
    question this poll asks about threads is asked of that one list.
    """
    settled = state_step(mr)
    if settled:
        return settled

    if needs_target_merged_in(mr):
        update = merge_target_into_branch(worktree, str(mr.target_branch))
        print(f"Merge-readiness: {update.detail}")
        return MergeStep(
            outcome=None, detail=update.detail, pushed=update.pushed, acted=True
        )

    theirs = threads_awaiting_answer(discussions, username)
    ours = own_unresolved_threads(discussions, username)
    if theirs or ours:
        return _address_threads(mr, worktree, theirs, ours)

    return MergeStep(outcome=None, detail="waiting to be merged", pushed=False)


# A merge request title is the subject of the squashed commit, so it is held to the
# same rule: type(scope): description, lowercase after the colon, 72 characters at most.
CONVENTIONAL_SUBJECT = re.compile(
    r"^(?:feat|fix|refactor|docs|chore|test|ci|build|perf|style|revert)"
    r"(?:\([^)]+\))?: [a-z0-9].*$"
)
MAX_TITLE_LENGTH = 72


def title_shortfall(title: str) -> str:
    """Why the title is not a conventional commit subject, empty when it is."""
    if DRAFT_PREFIX.match(title):
        return "it still says Draft"
    if len(title) > MAX_TITLE_LENGTH:
        return f"it is {len(title)} characters, over {MAX_TITLE_LENGTH}"
    if not CONVENTIONAL_SUBJECT.match(title):
        return "it is not 'type(scope): lowercase description'"
    return ""


def _checkout_shortfall(mr: ProjectMergeRequest, worktree: BranchWorktree) -> list[str]:
    """What the branch's own checkout says is not finished.

    An approval is read as "this is what would be merged", so the thing on the server
    has to be the thing that was worked on. A checkout holding an open merge, or
    uncommitted work, or commits origin has not seen, means the branch a person would
    merge is not the branch the run has.
    """
    unmet = []
    if merge_in_progress(worktree):
        unmet.append("a merge is still open in its checkout")
    if worktree.repo.is_dirty(untracked_files=True):
        unmet.append("its checkout has uncommitted changes")

    try:
        unpushed = int(
            worktree.repo.git.rev_list(
                "--count", f"origin/{worktree.branch}..HEAD"
            ).strip()
        )
    except (GitCommandError, ValueError):
        unmet.append("what origin carries for the branch could not be read")
        return unmet

    if unpushed:
        unmet.append(f"{unpushed} commit(s) have not reached origin")
    if str(mr.sha) != str(worktree.repo.head.commit.hexsha):
        unmet.append("the merge request is not on the branch's head commit")
    return unmet


def _pipeline_shortfall(
    mr: ProjectMergeRequest, pipeline: ProjectPipeline | None
) -> str:
    """Why the MR's pipeline is not evidence that its head commit passed.

    An approval granted beside a running or failing pipeline cannot be told from one
    granted on green, and the approval is what a person reads when deciding what to
    merge. A pipeline that passed on some other commit says as little.
    """
    if pipeline is None:
        return "no pipeline has been read for it"
    status = str(getattr(pipeline, "status", "") or "unknown")
    if status != "success":
        return f"its pipeline is {status}"
    if str(getattr(pipeline, "sha", "") or "") != str(mr.sha):
        return "its pipeline ran a different commit"
    return ""


def readiness(
    mr: ProjectMergeRequest,
    worktree: BranchWorktree,
    discussions: list[ProjectMergeRequestDiscussion],
    pipeline: ProjectPipeline | None,
) -> MergeReadiness:
    """Whether the MR may carry the run's approval.

    The approval is what a person reads to find the merge requests worth merging, so it
    stands for every one of these at once and is taken back the moment any stops being
    true. "Nothing was pushed this poll" is not one of them: a fix agent that changed
    nothing, a thread answered without a code change and an API read that failed all
    push nothing, and none of them means the merge request is ready.

    `discussions` answers both thread questions -- whether a review ever ran, and
    whether anything is still open -- from the one collection the caller read.
    """
    unmet = []
    if not review_threads_among(discussions):
        unmet.append("no AI review has run on it")
    open_threads = len(unresolved_among(discussions))
    if open_threads:
        unmet.append(f"{open_threads} discussion(s) are still open")
    shortfall = _pipeline_shortfall(mr, pipeline)
    if shortfall:
        unmet.append(shortfall)
    if mr_description_is_unwritten(str(getattr(mr, "description", "") or "")):
        unmet.append("the description says nothing about the branch")
    if needs_target_merged_in(mr):
        unmet.append("it does not merge into its target")
    shortfall = title_shortfall(str(mr.title))
    if shortfall:
        unmet.append(f"the title is wrong: {shortfall}")
    unmet += _checkout_shortfall(mr, worktree)
    return MergeReadiness(ready=not unmet, unmet=unmet)
