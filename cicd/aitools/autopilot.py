"""Driving one issue from open to a merged merge request, without user interaction.

Nothing here raises `SystemExit`: a strand that exits takes its result with it, and the
milestone summary then silently loses an issue. Every failure becomes an outcome.
"""

import logging
import os
import tempfile
import time
from collections.abc import Callable

from git import Repo
from git.exc import GitCommandError
from gitlab.exceptions import GitlabError
from gitlab.v4.objects import (
    Project,
    ProjectIssue,
    ProjectMergeRequest,
    ProjectMergeRequestDiscussion,
    ProjectPipeline,
)

from ._common import fix_failing_job_and_push, generate_mr_description
from .aitools import run_agent
from .branch_update import (
    merge_in_progress,
    merge_target_into_branch,
    push_branch,
    refresh_for_change,
)
from .cmd_mr_review import run_review_cycle
from .git_helpers import (
    build_initial_mr_description,
    load_mr_template,
    mr_description_is_unwritten,
)
from .gitlab_api import (
    API_ERRORS,
    DRAFT_PREFIX,
    PIPELINE_WAITING_STATUSES,
    create_branch_and_mr_for_issue,
    fetch_discussions,
    fetch_latest_pipeline_for_mr,
    find_merged_mr_for_issue_branch,
    find_open_mr_for_issue,
    mr_has_review_threads,
    pipeline_matches_head,
    slugify_issue_title,
    start_mr_pipeline,
    update_mr,
)
from .merge_watch import merge_step, readiness, state_step
from .models import (
    AgentRun,
    AutopilotOutcome,
    AutopilotPhase,
    AutopilotResult,
    AutopilotSettings,
    BranchProgress,
    BranchWorktree,
    ImplementAttempt,
    IssueBranchResult,
    MergeStep,
    PipelineStart,
    ResumePoint,
    RunRounds,
    StrandContext,
)
from .mr_metadata import (
    approve_mr,
    current_user_id,
    current_username,
    ensure_assignee,
    ensure_mr_milestone,
    revoke_mr_approval,
)
from .prompts import build_implement_prompt
from .resume import (
    FROM_SCRATCH,
    adds_nothing_to_target,
    branch_progress,
    detect_resume_point,
    resume_note,
)
from .worktree import acquire_branch_worktree, release_branch_worktree

logger = logging.getLogger(__name__)

DEFAULT_AUTOPILOT_SETTINGS = AutopilotSettings()

# What one poll of the merge wait may fail with without ending the run: every GitLab
# read, and the pushes a thread answer and a target merge make.
MERGE_WAIT_ERRORS: tuple[type[Exception], ...] = API_ERRORS + (GitCommandError,)

# How an agentic run is performed, so a caller can supply one that does not need a
# backend installed.
AgentRunner = Callable[[str, BranchWorktree, str], AgentRun]


def _find_or_create_issue_mr(
    project: Project, issue: ProjectIssue, repo: Repo
) -> IssueBranchResult:
    """Return the issue's open MR and branch, creating both when there are none."""
    mr = find_open_mr_for_issue(project, issue)
    if mr:
        result = IssueBranchResult(mr=mr, branch_name=mr.source_branch)
        print(f"Found existing MR !{result.mr.iid} on branch {result.branch_name}")
        return result

    try:
        result = create_branch_and_mr_for_issue(project, issue, load_mr_template(repo))
    except GitlabError as e:
        # A re-run after the previous MR was closed finds the branch already there.
        logger.info("Could not create a branch for issue #%s: %s", issue.iid, e)
        result = _mr_on_existing_branch(project, issue, repo)
    print(f"Created MR !{result.mr.iid} on branch {result.branch_name}")
    return result


def _already_settled(project: Project, issue: ProjectIssue) -> AutopilotResult | None:
    """The terminal result for an issue there is no work to drive, else None.

    An issue reaches its strand having waited behind `--parallel` for as long as the
    milestone takes, and its own merge request can merge and close it in that time.
    Driving it again opens a second merge request -- the merged one is not *open*, so
    nothing finds it -- recreates the branch GitLab deleted on merge, and puts a review
    pass and its fixes on work that is already on the target.
    """
    if str(issue.state) != "opened":
        return _failure("issue_closed", f"#{issue.iid} is {issue.state}")

    try:
        merged = find_merged_mr_for_issue_branch(project, issue)
    except API_ERRORS as e:
        # Unreadable means unknown, and the run carries on: refusing to work an issue
        # over one request that did not land is the more expensive way to be wrong.
        logger.warning("Could not read the MRs of issue #%s: %s", issue.iid, e)
        return None

    if merged:
        return _failure(
            "already_merged",
            f"!{merged.iid} merged {merged.source_branch}, so its work is on "
            f"{merged.target_branch} and this issue needs a branch of its own",
        )
    return None


def _mr_on_existing_branch(
    project: Project, issue: ProjectIssue, repo: Repo
) -> IssueBranchResult:
    """Open an MR for an issue whose branch is already on the server."""
    branch_name = f"{issue.iid}-{slugify_issue_title(issue.title)}"
    mr = project.mergerequests.create(
        {
            "source_branch": branch_name,
            "target_branch": "main",
            "title": f"Draft: {issue.title}",
            "description": build_initial_mr_description(
                load_mr_template(repo), issue.iid
            ),
        }
    )
    return IssueBranchResult(mr=mr, branch_name=branch_name)


def _failure(
    outcome: AutopilotOutcome,
    detail: str,
    result: IssueBranchResult | None = None,
    worktree: BranchWorktree | None = None,
    resumed_from: AutopilotPhase = "implement",
) -> AutopilotResult:
    """Build a terminal result for an issue whose MR was not merged.

    The issue is filled in by the one caller that knows it, which is also what carries
    the green loop's own result back.
    """
    return AutopilotResult(
        issue_iid=0,
        outcome=outcome,
        branch_name=result.branch_name if result else None,
        mr_iid=result.mr.iid if result else None,
        mr_url=result.mr.web_url if result else None,
        pipeline_id=None,
        pipeline_status=None,
        fix_rounds=0,
        review_rounds=0,
        worktree_path=worktree.path if worktree else None,
        detail=detail,
        resumed_from=resumed_from,
    )


def _strand_for(
    project: Project,
    result: IssueBranchResult,
    worktree: BranchWorktree,
    settings: AutopilotSettings,
    resumed_from: AutopilotPhase,
) -> StrandContext:
    """Everything the run works on once its branch and MR exist."""
    return StrandContext(
        project=project,
        mr=result.mr,
        worktree=worktree,
        settings=settings,
        resumed_from=resumed_from,
        username=current_username(project),
    )


def _run_implement_agent(
    issue: ProjectIssue,
    worktree: BranchWorktree,
    runner: AgentRunner = run_agent,
    note: str = "",
) -> ImplementAttempt:
    """Run the implementation agent and report whether it committed anything.

    `note` describes work an interrupted run already left on the branch, so the agent
    finishes that rather than implementing the issue over again.
    """
    base_sha = worktree.repo.head.commit.hexsha
    with tempfile.TemporaryDirectory(
        prefix=".loom_implement_", dir=worktree.path
    ) as context_dir:
        with open(os.path.join(context_dir, "issue.md"), "w", encoding="utf-8") as f:
            f.write(f"# {issue.title}\n\n{issue.description or ''}")
        prompt = build_implement_prompt(issue, context_dir, note)
        run = runner(prompt, worktree, "implement")

    # Whether work happened is a question for git: the agent can exit 0 having changed
    # nothing, and it may push what it committed, which leaves origin/<branch>..HEAD
    # empty for a run that did everything asked of it.
    if worktree.repo.head.commit.hexsha == base_sha:
        detail = run.error or "the agent made no commit"
        if worktree.repo.is_dirty(untracked_files=True):
            detail = f"{detail}; it left uncommitted changes behind"
        return ImplementAttempt(committed=False, detail=detail)
    return ImplementAttempt(committed=True, detail="")


def _apply_mr_description(mr: ProjectMergeRequest, worktree: BranchWorktree) -> None:
    """Replace the MR's title and description with ones describing what landed."""
    parsed = generate_mr_description(mr, worktree.repo)
    if not parsed:
        return
    # A model handed a template whose title still said "Draft:" tends to hand it back.
    update_mr(mr, DRAFT_PREFIX.sub("", parsed.title), parsed.body)
    logger.info("Updated MR !%s", mr.iid)


def _head_sha(worktree: BranchWorktree) -> str:
    """The commit the branch points at on the server, as this checkout sees it."""
    try:
        worktree.repo.git.fetch("origin", worktree.branch)
        return str(worktree.repo.commit(f"origin/{worktree.branch}").hexsha)
    except GitCommandError as e:
        logger.warning("Could not read origin/%s: %s", worktree.branch, e)
        return str(worktree.repo.head.commit.hexsha)


def _pipeline_for_head(strand: StrandContext) -> ProjectPipeline | None:
    """The pipeline running the branch's current head, starting one if none is.

    A review fix pushes new commits, and reading success off the pipeline that preceded
    them would call the branch green on code nothing built.
    """
    project, mr, worktree = strand.project, strand.mr, strand.worktree
    try:
        head_sha = _head_sha(worktree)
        pipeline = fetch_latest_pipeline_for_mr(project, mr)
    except API_ERRORS as e:
        # A transient API failure must not end a run measured in hours.
        logger.warning("GitLab call failed, retrying after the poll interval: %s", e)
        return None

    if pipeline and pipeline_matches_head(pipeline, head_sha):
        return pipeline

    print(f"Waiting for a pipeline on {head_sha[:8]}...")
    restarted = start_mr_pipeline(project, mr, worktree.branch, strand.settings.limits)
    return restarted.pipeline


def _track_approval(
    strand: StrandContext,
    mr: ProjectMergeRequest,
    discussions: list[ProjectMergeRequestDiscussion],
    pipeline: ProjectPipeline | None,
) -> None:
    """Carry the run's approval for exactly as long as the MR is ready to merge.

    Every criterion is asked of the merge request itself rather than inferred from what
    this poll happened to do. "Nothing was pushed" is not readiness: a fix agent that
    changed nothing, a thread answered without a code change and a failed API read all
    push nothing, and an approval put on for any of those says a merge request is ready
    when it has open discussions and no description.

    Whether a review ever ran is read off `discussions` rather than off the run's own
    review counter: that counter is also set when a run resumes onto a branch an earlier
    one took green, which suppresses a second pass and says nothing about whether a
    first one ever happened. The threads a review leaves are the only durable evidence
    of one, so a pass that found nothing cannot be told from a pass that never ran and
    the MR stays unapprovable -- which is the safe way round, an approval withheld
    costing a person a glance and one granted wrongly reading as "somebody checked
    this".
    """
    check = readiness(mr, strand.worktree, discussions, pipeline)
    if check.ready:
        approve_mr(mr, strand.username)
        return
    if revoke_mr_approval(mr, strand.username):
        print(f"Approval withdrawn from !{mr.iid}: {'; '.join(check.unmet)}")


def _merge_wait_step(
    strand: StrandContext, rounds: RunRounds, pipeline: ProjectPipeline | None
) -> MergeStep:
    """Keep the MR ready once, reading it fresh so somebody else's merge is seen.

    Every GitLab and git call below is inside the guard: a run measured in days must
    not end because one request answered 502 or one push was not a fast-forward.
    `pipeline` is what the run last read for the branch head, which the approval needs
    and nothing else here does.
    """
    try:
        mr = strand.project.mergerequests.get(strand.mr.iid)

        if rounds.merge >= strand.settings.limits.max_merge_rounds:
            # The cap bounds the work, not the waiting: the MR is still watched for
            # being merged, it just stops being rewritten to keep it ready.
            settled = state_step(mr)
            return settled or MergeStep(
                outcome=None, detail="waiting to be merged", pushed=False
            )

        discussions = fetch_discussions(mr)
        step = merge_step(mr, strand.worktree, strand.username, discussions)
        if not step.outcome:
            _track_approval(strand, mr, discussions, pipeline)
        return step
    except MERGE_WAIT_ERRORS as e:
        return MergeStep(
            outcome=None, detail=f"keeping the MR ready did not land: {e}", pushed=False
        )


def _conclude_open_merge(worktree: BranchWorktree, target_branch: str) -> None:
    """Finish a merge a stopped run left open, before anything reads the checkout.

    It makes the checkout dirty, which reads as the implementation agent having left
    work behind, so the run would be sent back to the agent instead of finishing the
    merge.
    """
    if not merge_in_progress(worktree):
        return
    print(f"Concluding a merge left open in {worktree.path}")
    print(
        f"Merge-readiness: {merge_target_into_branch(worktree, target_branch).detail}"
    )


def _review_already_done(strand: StrandContext) -> bool:
    """Whether the MR has had its review pass, so this run owes it none.

    A review is for a merge request nobody has reviewed. One already carrying review
    threads has had its pass, and a second heaps fresh findings on top of the standing
    ones, a pass per restarted run.

    Having gone green is not the same thing and is not asked about here: a branch can
    pass CI having been reviewed by nobody, and an MR counted as reviewed for being
    green can never be reviewed and, since the approval asks for the same evidence,
    can never be approved.

    An MR whose threads cannot be read counts as reviewed: skipping a pass costs a
    review, and running a redundant one costs a merge request nobody can read.
    """
    try:
        return mr_has_review_threads(strand.mr)
    except API_ERRORS as e:
        logger.warning("Could not read the threads on MR !%s: %s", strand.mr.iid, e)
        return True


def _describe_pushed_head(strand: StrandContext, described_at: str) -> str:
    """Rewrite the MR's title and description when the branch has moved since the last.

    The description says what the branch contains, so it is owed a rewrite whenever the
    branch gains a commit -- the implementation, a review fix, a CI fix, a merge of the
    target. Returning the commit it was written for is what keeps that to once per
    push: a run polls every few minutes and the head only changes when something was
    pushed, so an MR nobody is touching is never reworded under its reviewers.
    """
    head = str(strand.worktree.repo.head.commit.hexsha)
    if head == described_at:
        return described_at
    _apply_mr_description(strand.mr, strand.worktree)
    return head


def _green_loop(
    strand: StrandContext, start: PipelineStart, resumed_green: bool = False
) -> AutopilotResult:
    """Take the MR green, then keep it mergeable until somebody merges it.

    A green pipeline is a checkpoint: the branch still has to survive its target moving
    and its reviewers being answered, and the run is over when the MR is merged, closed,
    or the clock runs out beside a passing pipeline.

    `resumed_green` starts the loop in that wait, for a branch an earlier run already
    took green — its pipeline is not re-read, its description is not rewritten and the
    review pass that run made is not made again.
    """
    worktree = strand.worktree
    limits = strand.settings.limits
    deadline = time.monotonic() + limits.overall_timeout_s
    rounds = RunRounds(
        review=(limits.max_review_rounds if _review_already_done(strand) else 0)
    )
    awaiting_merge = resumed_green
    # A branch an earlier run took green was described by it, so its current head
    # counts as already written about.
    described_at = str(worktree.repo.head.commit.hexsha) if resumed_green else ""
    pipeline = start.pipeline
    status = pipeline.status if pipeline else None

    def finish(outcome: AutopilotOutcome, detail: str) -> AutopilotResult:
        return AutopilotResult(
            issue_iid=0,
            outcome=outcome,
            branch_name=worktree.branch,
            mr_iid=strand.mr.iid,
            mr_url=strand.mr.web_url,
            pipeline_id=pipeline.id if pipeline else None,
            pipeline_status=status,
            fix_rounds=rounds.fix,
            review_rounds=rounds.review,
            worktree_path=worktree.path,
            detail=detail,
            resumed_from=strand.resumed_from,
        )

    # The clock bounds the work, never the waiting. A run that ended while its merge
    # request sat open would leave it unattended at the one moment it needs attending:
    # the target moves, the branch stops merging, and nobody is there to merge it back.
    while awaiting_merge or time.monotonic() < deadline:
        # Putting the MR in order happens every poll, not only once its pipeline has
        # passed: a branch that cannot merge, or whose findings nobody has answered,
        # is made no readier by another pipeline -- or by another review on top.
        step = _merge_wait_step(strand, rounds, pipeline)
        if step.outcome:
            return finish(step.outcome, step.detail)
        if step.acted:
            # Counted on the attempt rather than on the commit: an agent run costs a
            # turn and a context whether or not anything came of it, so a reviewer
            # asking something nobody can act on would otherwise be met with a fresh
            # agent every poll, unbounded, for as long as the MR stayed open.
            rounds = rounds._replace(merge=rounds.merge + 1)
        if step.pushed:
            # The branch moved, so any pipeline on it ran other code -- and the work
            # that follows gets the whole budget, having been asked for long after the
            # run began.
            awaiting_merge = False
            deadline = time.monotonic() + limits.overall_timeout_s
            continue

        # Before the wait, not after it: a branch can reach green having been reviewed
        # by nobody, and a run that only ever reviewed on the way there would leave
        # such an MR unreviewed for as long as it stayed open.
        #
        # The review runs in this strand rather than beside it: its fix agent commits in
        # this worktree, and a CI fix agent committing there at the same time would make
        # the two races on the index. The pipeline runs on GitLab meanwhile either way.
        if strand.settings.review and rounds.review < limits.max_review_rounds:
            rounds = rounds._replace(review=rounds.review + 1)
            cycle = run_review_cycle(strand.mr, worktree, post_comments=True, fix=True)
            print(
                f"Review pass {rounds.review}: {cycle.comments_found} finding(s), "
                f"{cycle.commits_pushed} commit(s) pushed, "
                f"{cycle.comments_resolved} thread(s) answered and resolved"
            )
            # Its fixes are commits like any other: the pipeline that passed ran code
            # the branch no longer carries.
            awaiting_merge = awaiting_merge and not cycle.commits_pushed
            continue

        if awaiting_merge:
            time.sleep(limits.poll_interval_s)
            continue

        # After everything above that can push, and before the pipeline is read: the
        # description describes the commit the pipeline is about to build.
        described_at = _describe_pushed_head(strand, described_at)

        # The last pipeline read is kept when this one cannot be: it is what the
        # approval is weighed against, and a 502 is no reason to withdraw one. A stale
        # pipeline cannot grant an approval either way -- readiness compares the
        # commit it ran against the one the MR is on.
        read = _pipeline_for_head(strand)
        if not read:
            time.sleep(limits.poll_interval_s)
            continue
        pipeline = read

        status = pipeline.status
        print(f"Pipeline #{pipeline.id}: {status}  {pipeline.web_url}")

        if status in PIPELINE_WAITING_STATUSES:
            time.sleep(limits.poll_interval_s)
            continue

        if status == "success":
            print(f"Pipeline green — waiting for !{strand.mr.iid} to be merged")
            awaiting_merge = True
            continue

        if status != "failed":
            return finish("pipeline_unresolved", f"pipeline ended as {status!r}")

        if rounds.fix >= limits.max_fix_rounds:
            return finish(
                "fix_rounds_exhausted",
                f"CI still failing after {rounds.fix} fix round(s)",
            )

        fix_failing_job_and_push(
            strand.project, pipeline, worktree, str(strand.mr.target_branch)
        )
        rounds = rounds._replace(fix=rounds.fix + 1)
        time.sleep(limits.poll_interval_s)

    return finish(
        "timed_out", f"gave up after {limits.overall_timeout_s}s of work on it"
    )


def _resume_point(
    project: Project,
    result: IssueBranchResult,
    worktree: BranchWorktree,
    progress: BranchProgress,
    settings: AutopilotSettings,
) -> ResumePoint:
    """The step this run starts at, announcing it when it is not the first one."""
    if not settings.resume:
        return FROM_SCRATCH
    point = detect_resume_point(
        project, result.mr, progress, worktree.repo.head.commit.hexsha
    )
    if point.phase != "implement":
        print(f"Resuming at '{point.phase}': {point.detail}")
    return point


def _to_green(
    project: Project,
    result: IssueBranchResult,
    worktree: BranchWorktree,
    settings: AutopilotSettings,
    resumed_from: AutopilotPhase,
) -> AutopilotResult:
    """Give the branch head a pipeline, then review and fix until it passes."""
    start = start_mr_pipeline(project, result.mr, worktree.branch, settings.limits)
    if not start.pipeline:
        return _failure(
            "pipeline_unresolved",
            f"no pipeline could be started: {start.detail}",
            result,
            worktree,
            resumed_from,
        )

    strand = _strand_for(project, result, worktree, settings, resumed_from)
    return _green_loop(strand, start)


def _wait_for_merge(
    project: Project,
    result: IssueBranchResult,
    worktree: BranchWorktree,
    settings: AutopilotSettings,
    point: ResumePoint,
) -> AutopilotResult:
    """Pick up a branch an earlier run already took green, and see it merged."""
    strand = _strand_for(project, result, worktree, settings, "done")
    start = PipelineStart(
        pipeline=point.pipeline, created=False, reopened=False, detail=point.detail
    )
    return _green_loop(strand, start, resumed_green=True)


def _drive_issue(
    project: Project,
    issue: ProjectIssue,
    base_repo: Repo,
    settings: AutopilotSettings,
    runner: AgentRunner,
) -> AutopilotResult:
    """Carry one issue through every step it has not already got past."""
    try:
        result = _find_or_create_issue_mr(project, issue, base_repo)
        # Checked on every run rather than only at creation: an MR opened before this
        # existed, or moved by hand, is put back where its issue is.
        ensure_mr_milestone(result.mr, issue)
        # Whoever is already assigned keeps their place; this only adds the user the
        # run speaks as, so the issue and the MR it is working on are both findable
        # among that user's. The issue matters for its own sake: `--assigned-to` reads
        # exactly this, and an issue nothing assigns is invisible to it.
        user_id = current_user_id(project)
        ensure_assignee(result.mr, user_id)
        ensure_assignee(issue, user_id)
    except API_ERRORS as e:
        return _failure("setup_failed", f"could not prepare an MR: {e}")

    try:
        worktree = acquire_branch_worktree(base_repo, result.branch_name)
    except (GitCommandError, RuntimeError) as e:
        return _failure("setup_failed", f"could not acquire a worktree: {e}", result)
    print(f"Worktree: {worktree.path}")

    target_branch = str(result.mr.target_branch)
    _conclude_open_merge(worktree, target_branch)
    progress = branch_progress(worktree, target_branch)
    point = _resume_point(project, result, worktree, progress, settings)
    if point.phase == "done":
        # A run killed between its pipeline going green and this is the one way an MR
        # reaches the end of its work still carrying the description it was opened
        # with. Regenerating one that is already written would only reword it, and
        # reviewers are reading it by then.
        if mr_description_is_unwritten(str(result.mr.description or "")):
            _apply_mr_description(result.mr, worktree)
        return _wait_for_merge(project, result, worktree, settings, point)

    no_work = ""
    if point.phase == "implement":
        # About to change code, so the branch is brought up to its target first: what
        # the agent writes is then written against the tree it will land in, and the
        # pipeline that follows builds the merge rather than something older.
        refresh_for_change(worktree, target_branch)
        attempt = _run_implement_agent(
            issue, worktree, runner, resume_note(progress, target_branch)
        )
        no_work = "" if attempt.committed else attempt.detail

    # Asked of the branch rather than taken from the step the run resumed at: what
    # follows undrafts the merge request and asks GitLab for a pipeline, and a branch
    # identical to its target is not something to do either to. GitLab refuses the
    # pipeline with a 405 that says nothing about why, by which point the merge request
    # is open, non-draft and carrying nothing for the reviewer it is waiting for.
    if not no_work and adds_nothing_to_target(worktree, target_branch):
        no_work = f"the branch adds nothing to origin/{target_branch}"

    if no_work:
        return _failure("no_commits", no_work, result, worktree, point.phase)

    sent = push_branch(worktree)
    if not sent.pushed:
        return _failure("setup_failed", sent.detail, result, worktree, point.phase)

    return _to_green(project, result, worktree, settings, point.phase)


def implement_issue_autonomously(
    project: Project,
    issue: ProjectIssue,
    base_repo: Repo,
    settings: AutopilotSettings = DEFAULT_AUTOPILOT_SETTINGS,
    *,
    runner: AgentRunner = run_agent,
) -> AutopilotResult:
    """Drive one issue from open to a merged merge request, with no user interaction.

    `base_repo` is only read: it supplies the MR template and the git directory the
    worktree is added to. Its checked-out branch is never touched — all commits happen
    in the issue's own worktree.

    The run starts at the first step the branch and its MR have not already got past, so
    an interrupted run is carried on rather than begun again. `settings.resume` turns
    that off and runs the implementation agent whatever state the branch is in.
    """
    print(f"\n=== Issue #{issue.iid}: {issue.title} ===")
    settled = _already_settled(project, issue)
    outcome = settled or _drive_issue(project, issue, base_repo, settings, runner)
    if outcome.outcome == "merged" and outcome.worktree_path:
        # Only once the MR is merged: every other ending leaves work the branch's
        # checkout is the place to pick up from.
        removal = release_branch_worktree(base_repo, outcome.worktree_path)
        print(
            f"Worktree: {removal.detail}"
            if removal.removed
            else f"Worktree kept ({removal.detail}): {outcome.worktree_path}"
        )
    return outcome._replace(issue_iid=issue.iid)
