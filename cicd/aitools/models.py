from typing import Literal, NamedTuple

from git import Repo
from gitlab.v4.objects import (
    Project,
    ProjectIssue,
    ProjectIssueDiscussion,
    ProjectMergeRequest,
    ProjectMergeRequestDiscussion,
    ProjectPipeline,
)


class CommitMessage(NamedTuple):
    """Parsed commit message split into title and body."""

    title: str
    body: str


class JobRef(NamedTuple):
    """Parsed GitLab job reference from a URL or bare job ID."""

    project_path: str | None
    job_id: int


class PipelineRef(NamedTuple):
    """Parsed GitLab pipeline reference from a URL or bare pipeline ID."""

    project_path: str | None
    pipeline_id: int


class IssueRef(NamedTuple):
    """Parsed GitLab issue reference from a URL or bare issue ID."""

    project_path: str | None
    issue_id: int


class MilestoneRef(NamedTuple):
    """Parsed GitLab milestone reference from a URL or bare milestone IID."""

    project_path: str | None
    milestone_iid: int


class MRRef(NamedTuple):
    """Parsed GitLab MR reference from a URL or bare MR IID."""

    project_path: str | None
    mr_iid: int


class MRContext(NamedTuple):
    """MR metadata passed to AI for prompt generation."""

    title: str = ""
    description: str = ""
    user_instructions: str = ""


class IssueTarget(NamedTuple):
    """The repository, project and issue an issue reference names."""

    repo: Repo
    project: Project
    issue: ProjectIssue


class IssueBranchResult(NamedTuple):
    """Result of preparing a branch for an issue implementation."""

    mr: ProjectMergeRequest
    branch_name: str


class DiscussionReply(NamedTuple):
    """A generated reply for a single MR review discussion."""

    discussion: ProjectMergeRequestDiscussion
    location: str
    reply: str


class IssueNoteReply(NamedTuple):
    """A generated reply for a single issue comment thread."""

    discussion: ProjectIssueDiscussion
    reply: str


class DiffRange(NamedTuple):
    """The two tree-ishes whose diff is a branch's own contribution to its target."""

    left: str  # baseline: "origin/<target>", or a merge-base sha when degraded
    right: str  # branch content: the merged tree sha, or the branch ref itself
    ref: str  # the branch ref this range was resolved for
    strategy: Literal["merge-tree", "merge-base"]
    behind_count: int  # commits on origin/<target> not reachable from the branch


class FileDiffMap(NamedTuple):
    """Per-file diff data for a branch relative to its target branch."""

    stat: str
    files: dict[str, str]  # file_path -> raw diff text


class DiffChunk(NamedTuple):
    """A chunk of file diffs grouped for summarization."""

    files: list[str]  # file paths in this chunk
    diff: str  # concatenated diff text for those files


class ReviewComment(NamedTuple):
    """A single AI review comment with optional inline file/line position."""

    file: str | None  # repo-relative path, or None for a general MR comment
    line: int | None  # line number in the new file, or None if not applicable
    severity: str  # "Critical", "High", or "Low"
    body: str  # the comment text
    context: str | None  # relevant code snippet(s) to show alongside the comment


class BranchWorktree(NamedTuple):
    """The checkout a subcommand does its work in, dedicated to one branch."""

    repo: Repo
    path: str  # absolute, unlike Repo.working_dir which may be None
    branch: str
    created: bool  # this call added the worktree
    in_place: bool  # this is the invoking checkout, no worktree was added


class WorktreeRemoval(NamedTuple):
    """Whether a finished branch's checkout was removed, and why not."""

    removed: bool
    detail: str


class WorktreeEnvironment(NamedTuple):
    """Whether a checkout has a devenv environment of its own, and how to enter it."""

    ready: bool
    prefix: list[str]  # argv prefix entering it, empty when none is needed
    reason: str  # why it is not ready, "" when it is


class AgentCommand(NamedTuple):
    """The argv and stdin of one headless agent invocation."""

    argv: list[str]
    stdin_text: str  # "" when the prompt travels in argv


class AgentEvent(NamedTuple):
    """One decoded line of a backend's streaming output."""

    kind: str  # "system", "assistant", "result" or "other"
    summary: str  # one-line progress text, "" when there is nothing to show
    is_error: bool
    turns: int  # turns reported on a result event, 0 otherwise


class AgentOutcome(NamedTuple):
    """What the agent's output stream said, independent of how the process ended."""

    reported_error: bool
    turns: int
    last_text: str


class AgentExecution(NamedTuple):
    """How the backend process itself ended, before it is judged."""

    exit_code: int
    killed: str  # why the watchdog killed it, "" when it exited on its own
    outcome: AgentOutcome


class AgentRun(NamedTuple):
    """Outcome of one headless agentic run."""

    ok: bool
    exit_code: int  # -1 when the watchdog killed the process
    duration_s: float
    turns: int
    transcript_path: str
    error: str  # short reason when ok is False, "" otherwise


AutopilotOutcome = Literal[
    "merged",  # somebody merged the MR, which is the only way a run is finished
    "mr_closed",  # somebody closed the MR instead of merging it
    "no_commits",  # the implement agent produced no commit
    "fix_rounds_exhausted",  # the fix-round cap was spent, CI still failing
    "timed_out",  # the overall wall clock elapsed
    "pipeline_unresolved",  # terminal status that is neither success nor failed
    "setup_failed",  # worktree, branch/MR or push error
    "issue_closed",  # the issue closed before the run reached it
    "already_merged",  # a merged MR carries the issue's branch, so its work has landed
]

# The outcomes that mean the run did what it was asked. A run only reaches one of these
# by being merged: the clock bounds the work and never the waiting, so an MR left open
# keeps its strand rather than freeing it.
AUTOPILOT_SUCCESS: frozenset[str] = frozenset({"merged"})

# The steps one issue's run passes through, in the order it passes through them. A rerun
# starts at the first one the branch and its MR have not got past.
AutopilotPhase = Literal[
    "implement",  # the branch carries no finished work of its own
    "push",  # the work is committed, origin does not have it
    "pipeline",  # the branch is pushed, nothing is running its head commit
    "green",  # a pipeline is running the head; the review and CI loop is left
    "done",  # that pipeline passed and the MR is out of Draft
]


class BranchProgress(NamedTuple):
    """What a branch's own checkout says about how far its implementation got."""

    own_commits: int  # commits the target branch does not have
    unpushed: int  # commits origin/<branch> does not have
    dirty: bool  # uncommitted or untracked files in the checkout


class ResumePoint(NamedTuple):
    """The step a run of an issue starts at, and what settled it."""

    phase: AutopilotPhase
    detail: str  # the observation behind the phase, for the run's log
    pipeline: ProjectPipeline | None = None  # the head's pipeline, when there is one


class AutopilotLimits(NamedTuple):
    """Caps bounding one issue's autonomous run."""

    max_fix_rounds: int = 5
    max_review_rounds: int = 1
    # How many times a run may act on the MR while waiting to be merged — merging the
    # target back in, or answering a review thread. Each one pushes and sends the
    # branch back through CI, so this is the brake on a loop that could otherwise
    # rewrite a branch all day against a reviewer who keeps asking.
    max_merge_rounds: int = 10
    overall_timeout_s: int = 4 * 3600
    poll_interval_s: int = 180
    pipeline_grace_s: int = 120
    pipeline_grace_poll_s: int = 5


class AutopilotSettings(NamedTuple):
    """What bounds and shapes one issue's autonomous run."""

    limits: AutopilotLimits = AutopilotLimits()
    review: bool = True
    resume: bool = True


class RunRounds(NamedTuple):
    """How many times a run has had to act, against the caps that bound it."""

    fix: int = 0
    review: int = 0
    merge: int = 0


class StrandContext(NamedTuple):
    """Everything one issue's run works on after its branch exists."""

    project: Project
    mr: ProjectMergeRequest
    worktree: BranchWorktree
    settings: AutopilotSettings
    resumed_from: AutopilotPhase = "implement"
    # Whose notes count as this run's own answers, so a thread it has already replied
    # to is not answered again every poll. Empty when the server would not say.
    username: str = ""


class MergeReadiness(NamedTuple):
    """Whether an MR may carry the run's approval, and what is missing if not."""

    ready: bool
    unmet: list[str]  # one phrase per criterion, in the order they are checked


class BranchUpdate(NamedTuple):
    """What merging a branch's target back into it did."""

    up_to_date: bool  # the branch already carried its target, so nothing was merged
    pushed: bool
    detail: str


class ReviewAnswer(NamedTuple):
    """What answering a round of review threads did."""

    threads: int
    pushed: bool
    detail: str


class MergeStep(NamedTuple):
    """One poll's worth of keeping an MR ready, and whether that ended the wait."""

    outcome: AutopilotOutcome | None  # set once the wait is over
    detail: str
    pushed: bool  # the branch moved, so its pipeline has to pass again
    # Work was done on the MR this poll, whether or not it reached a commit. This is
    # what counts against the merge-round cap: an agent run costs a turn and a context
    # even when it changes nothing, so a reviewer asking something nobody can act on
    # would otherwise be answered with a fresh agent every poll for ever.
    acted: bool = False


class AutopilotResult(NamedTuple):
    """Terminal state of one issue's autonomous run."""

    issue_iid: int
    outcome: AutopilotOutcome
    branch_name: str | None
    mr_iid: int | None
    mr_url: str | None
    pipeline_id: int | None
    pipeline_status: str | None
    fix_rounds: int
    review_rounds: int
    worktree_path: str | None
    detail: str  # why it ended as it did, "" when green
    resumed_from: AutopilotPhase = "implement"


class ImplementAttempt(NamedTuple):
    """Whether the implementation agent left a commit behind, and why not."""

    committed: bool
    detail: str


class FixRoundResult(NamedTuple):
    """What one CI-failure fix round changed."""

    job_id: int | None
    commits_pushed: int
    pushed: bool


class ReviewFindings(NamedTuple):
    """The findings of one review agent run, with the range they were found in."""

    comments: list[ReviewComment]
    diff_range: DiffRange
    run_ok: bool


class ReviewCycleResult(NamedTuple):
    """Outcome of one automated review-and-fix pass over an MR."""

    comments_found: int
    comments_posted: int
    fixed: bool
    commits_pushed: int
    comments_resolved: int = 0


class PipelineStart(NamedTuple):
    """How the MR's current pipeline came to exist."""

    pipeline: ProjectPipeline | None
    created: bool  # this run called mr.pipelines.create()
    reopened: bool  # the MR had to be closed and reopened first
    detail: str


class MilestoneWatch(NamedTuple):
    """Where a milestone run re-reads its work list, and how often.

    A milestone run is long-lived — a strand lives until its MR is merged — so issues
    are triaged into the milestone while it is going. Watching turns the drain loop into
    one that keeps asking, which also means it no longer ends on its own.

    The milestone is held as an iid and resolved again on every read, because the issues
    API matches a milestone by title: a milestone renamed mid-run answers a stale title
    with an empty list, and an empty list is how "nothing new" is written.
    """

    project: Project
    milestone_iid: int
    assigned_to: str | None  # the --assigned-to filter, applied to each re-read too
    interval_s: int


class MilestonePoll(NamedTuple):
    """What one re-read of a watched milestone found.

    Whether the milestone could be read at all is kept apart from what it holds: a token
    that has expired and a milestone that has been deleted both answer with no issues
    forever, and a quiet milestone answers with no issues too.
    """

    read: bool
    issues: list[ProjectIssue]  # the open ones this run has not taken on


class TmuxOutcome(NamedTuple):
    """What came of one tmux invocation.

    A command that exited non-zero has answered the question it was asked; one that
    timed out or could not be spawned has not, and the two mean different things to a
    caller deciding whether a session is gone.
    """

    ran: bool  # False when tmux could not be run to completion at all
    returncode: int | None  # None when it did not run
    stdout: str


# Whether a milestone's session is on its socket. "unknown" is a probe that could not
# be made, not a session that is not there.
SessionPresence = Literal["present", "absent", "unknown"]


class StrandSession(NamedTuple):
    """The tmux session a milestone's strands run in."""

    socket: str
    name: str
    cwd: str
    milestone_iid: int


class StrandCommandSpec(NamedTuple):
    """The run settings a strand's own aitools invocation carries on its command
    line."""

    backend: str
    model: str
    max_fix_rounds: int
    timeout_minutes: int
    review: bool
    resume: bool


class StrandWindow(NamedTuple):
    """One tmux window running one issue's autopilot."""

    issue_iid: int
    window_name: str


class StrandStatus(NamedTuple):
    """Live state of one strand window."""

    issue_iid: int
    window_name: str
    dead: bool
    exit_code: int | None


class StrandOutcome(NamedTuple):
    """How one strand ended, as the scheduler saw it.

    A strand whose window never opened, and one whose session went away while it was
    still running, both report no exit code -- and neither is a failure of the issue, so
    the summary says which it was rather than printing "exit None".
    """

    exit_code: int | None  # None when no window ever reported one
    detail: str
