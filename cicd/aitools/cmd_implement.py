import argparse
import logging
import os
import signal
import sys
import time

from git import Repo
from gitlab.v4.objects import Project, ProjectIssue, ProjectMilestone

from ._common import _get_gitlab_client_or_exit, resolve_issue_target
from .autopilot import implement_issue_autonomously
from .gitlab_api import (
    API_ERRORS,
    fetch_milestone_by_ref,
    fetch_open_issues_for_milestone,
    filter_issues_assigned_to,
    find_milestone_by_iid,
    get_project,
    parse_milestone_url_or_id,
)
from .models import (
    AUTOPILOT_SUCCESS,
    AutopilotLimits,
    AutopilotResult,
    AutopilotSettings,
    MilestonePoll,
    MilestoneWatch,
    StrandCommandSpec,
    StrandOutcome,
    StrandSession,
    StrandWindow,
)
from .tmux_runner import (
    STRAND_POLL_INTERVAL_S,
    discard_placeholder,
    ensure_tmux_available,
    kill_session,
    list_strands,
    live_strands,
    log_path,
    reap_strand_window,
    session_exists,
    session_name,
    session_presence,
    socket_path,
    start_session,
    start_strand,
    strand_command,
)
from .worktree import devenv_root

logger = logging.getLogger(__name__)

# A strand the scheduler never heard an exit from: its window was gone before it
# reported one, which is what a session killed by hand leaves behind.
UNREPORTED = StrandOutcome(
    exit_code=None, detail="unknown — its window was gone before it reported"
)
NEVER_OPENED = StrandOutcome(exit_code=None, detail="never started — tmux refused it")
# An issue still behind `--parallel` when the run ended, which is the steady state of a
# watching run rather than the rarity it is in one that drains.
NEVER_STARTED = StrandOutcome(
    exit_code=None, detail="never started — still queued when the run ended"
)
# A strand still working in its window when the run is stopped around it.
STOPPED_WITH_THE_RUN = StrandOutcome(exit_code=None, detail="stopped with the run")
# An issue whose own merge request merged while it waited behind `--parallel`.
CLOSED_WHILE_QUEUED = StrandOutcome(
    exit_code=None, detail="not started — the issue closed while it waited"
)
# The outcomes of a strand that opened no window, and so wrote no log to point at.
_WITHOUT_A_LOG = (NEVER_OPENED, NEVER_STARTED, CLOSED_WHILE_QUEUED)

# How many polls in a row may read nothing before the run says so. A watch that can
# never succeed again — a deleted milestone, an expired token, lost project access —
# otherwise looks exactly like a milestone nobody is triaging into.
UNREADABLE_POLLS_BEFORE_WARNING = 3


def _settings_from_args(args: argparse.Namespace) -> AutopilotSettings:
    """Build the run's caps and switches from the command line."""
    return AutopilotSettings(
        limits=AutopilotLimits(
            max_fix_rounds=args.max_fix_rounds,
            overall_timeout_s=args.timeout_minutes * 60,
        ),
        review=not args.no_review,
        resume=not args.no_resume,
    )


def _spec_from_args(args: argparse.Namespace) -> StrandCommandSpec:
    """Build the settings a strand repeats on its own command line."""
    return StrandCommandSpec(
        backend=args.backend,
        model=args.model,
        max_fix_rounds=args.max_fix_rounds,
        timeout_minutes=args.timeout_minutes,
        review=not args.no_review,
        resume=not args.no_resume,
    )


def _report(result: AutopilotResult) -> None:
    """Print one issue's terminal state."""
    print(f"\n--- Issue #{result.issue_iid}: {result.outcome} ---")
    if result.resumed_from != "implement":
        print(f"Resumed:   at '{result.resumed_from}'")
    if result.mr_url:
        print(f"MR:        !{result.mr_iid}  {result.mr_url}")
    if result.worktree_path:
        print(f"Worktree:  {result.worktree_path}")
    if result.pipeline_id:
        print(f"Pipeline:  #{result.pipeline_id} ({result.pipeline_status})")
    print(f"Rounds:    {result.fix_rounds} fix, {result.review_rounds} review")
    if result.detail:
        print(f"Detail:    {result.detail}")


def cmd_implement(args: argparse.Namespace) -> None:
    """Implement a GitLab issue autonomously, through to a merged MR."""
    target = resolve_issue_target(args.issue_number)
    repo, project, issue = target.repo, target.project, target.issue

    print(f"\nIssue #{issue.iid}: {issue.title}")
    print(f"URL: {issue.web_url}")
    print(f"Labels: {', '.join(issue.labels) if issue.labels else '(none)'}")

    result = implement_issue_autonomously(
        project, issue, repo, _settings_from_args(args)
    )
    _report(result)
    if result.outcome not in AUTOPILOT_SUCCESS:
        sys.exit(1)


def _implement_sequentially(
    project: Project,
    issues: list[ProjectIssue],
    repo: Repo,
    args: argparse.Namespace,
) -> list[AutopilotResult]:
    """Run every issue's strand in this process, one after another."""
    settings = _settings_from_args(args)
    return [
        implement_issue_autonomously(project, issue, repo, settings) for issue in issues
    ]


def _strand_session(repo: Repo, milestone_iid: int) -> StrandSession:
    """Describe the tmux session a milestone's strands run in."""
    return StrandSession(
        socket=socket_path(milestone_iid),
        name=session_name(milestone_iid),
        cwd=devenv_root(repo),
        milestone_iid=milestone_iid,
    )


def _launch_strand(
    session: StrandSession, issue: ProjectIssue, args: argparse.Namespace
) -> StrandWindow | None:
    """Open the tmux window that implements one issue, None when tmux refused."""
    strand_log = log_path(session.milestone_iid, issue.iid)
    command = strand_command(session.cwd, issue.iid, _spec_from_args(args))
    window = start_strand(session, issue.iid, command, strand_log)
    if not window:
        print(f"Issue #{issue.iid} could not be started — tmux opened no window")
        return None
    print(f"Issue #{issue.iid} started in window {window.window_name}")
    print(f"  log: {strand_log}")
    return window


def _still_open(project: Project, issue: ProjectIssue) -> bool:
    """Whether the issue is still open, read now rather than when the list was taken.

    An issue waits behind `--parallel` for as long as the milestone takes, and its own
    merge request can merge and close it in that time. A strand started for a closed
    issue works it again: finding no *open* merge request it opens a second one,
    recreates the branch GitLab deleted on merge, and sets a review pass and its fixes
    on code that is already on the target.

    An issue that cannot be read is taken as open, since the run's own queue is better
    evidence than one request that did not land.
    """
    try:
        return str(project.issues.get(issue.iid).state) == "opened"
    except API_ERRORS as e:
        logger.warning(
            "Could not re-read issue #%s before starting it: %s", issue.iid, e
        )
        return True


def _outcome_of(
    issue_iid: int, finished: dict[int, StrandOutcome], still_queued: set[int]
) -> StrandOutcome:
    """How one issue ended, for an issue the scheduler heard no exit from.

    An issue still in the queue was never handed to tmux at all, so it is reported as
    never started rather than as a window that vanished before it reported.
    """
    if issue_iid in finished:
        return finished[issue_iid]
    return NEVER_STARTED if issue_iid in still_queued else UNREPORTED


def _stopped_outcomes(running: dict[str, StrandWindow]) -> dict[int, StrandOutcome]:
    """How the strands still in their windows ended when the run is stopped around them.

    They go down with the session their parent tears down on the way out, which is not
    the vanished window `UNREPORTED` describes — and for a watching run, whose ordinary
    end is being stopped, that is most of what the summary has to report.
    """
    return {window.issue_iid: STOPPED_WITH_THE_RUN for window in running.values()}


def _summarize_strands(
    session: StrandSession,
    issues: list[ProjectIssue],
    finished: dict[int, StrandOutcome],
    still_queued: set[int],
) -> int:
    """Report how every strand ended.

    The session is torn down by the caller whatever happens here, so what a strand
    printed is read from its log rather than from scrollback that no longer exists. An
    issue that opened no window has no log, and naming a file that was never written
    reads as a strand whose output went missing.
    """
    print("\n--- Milestone summary ---")
    outcomes = {
        issue.iid: _outcome_of(issue.iid, finished, still_queued) for issue in issues
    }
    for issue in issues:
        outcome = outcomes[issue.iid]
        line = f"#{issue.iid}: {outcome.detail}"
        if outcome not in _WITHOUT_A_LOG:
            line += f"  log: {log_path(session.milestone_iid, issue.iid)}"
        print(line)

    failed = [iid for iid, outcome in outcomes.items() if outcome.exit_code != 0]
    if failed:
        print(f"\n{len(failed)} strand(s) did not finish — see the logs above.")
        return 1
    return 0


def _raise_interrupt(signum: int, _frame: object) -> None:
    """Turn a termination signal into the exception the cleanup path already knows."""
    raise KeyboardInterrupt(f"signal {signum}")


def _stop_on_signals() -> None:
    """Make a terminated parent run its cleanup instead of dying where it stands.

    Python's default handling of SIGTERM and SIGHUP ends the process without unwinding,
    so neither `finally` nor any `except` runs and the session is left behind with its
    strands in it. Raising instead sends both down the same path as Ctrl-C. SIGKILL
    cannot be caught, and a session that outlives one is cleared by the next run.
    """
    for signum in (signal.SIGTERM, signal.SIGHUP):
        try:
            signal.signal(signum, _raise_interrupt)
        except (ValueError, OSError) as e:
            # Only the main thread of the main interpreter may install handlers.
            logger.debug("Could not handle signal %s: %s", signum, e)


def _clear_finished_session(session: StrandSession) -> None:
    """Free the milestone's session, or refuse while strands are still running in it.

    The tmux server outlives the run that started it, so an interrupted milestone leaves
    its session behind with every window dead. What those windows held is already on
    disk under the strand logs, so the session is cleared rather than reported as a
    conflict the user has to resolve by hand.
    """
    if not session_exists(session.socket, session.name):
        return

    live = live_strands(list_strands(session.socket, session.name))
    if live:
        running = ", ".join(f"#{issue_iid}" for issue_iid in live)
        raise RuntimeError(
            f"Strands for issue(s) {running} are still running in this milestone's "
            f"session. Watch them with `tmux -S {session.socket} attach -t "
            f"{session.name}`, or end them with `tmux -S {session.socket} kill-server`."
        )

    print("Clearing the finished session left behind by an earlier run.")
    kill_session(session.socket, session.name)


def _refuse_unrunnable_watch(args: argparse.Namespace) -> None:
    """Stop before any work on a `--poll-interval` this command cannot honour."""
    if args.poll_interval is None:
        return
    if args.poll_interval < 1:
        logger.error(
            "--poll-interval takes a positive number of minutes, not %d",
            args.poll_interval,
        )
        sys.exit(1)
    if args.no_tmux:
        logger.error(
            "--poll-interval needs tmux: --no-tmux works one issue at a time in this "
            "process and takes its list once"
        )
        sys.exit(1)


def _announce_work_list(
    issues: list[ProjectIssue], scope: str, parallel: int, watching: bool
) -> None:
    """Say what the run starts with, which a watching run may have none of."""
    if not issues:
        print(f"\nNo open issues in {scope}{' yet' if watching else ''}.")
        return
    print(f"\nOpen issues in {scope}:")
    for issue in issues:
        print(f"  #{issue.iid}: {issue.title}")
    print(f"\nRunning {min(parallel, len(issues))} strand(s) at a time.")


def _watch_from_args(
    project: Project, milestone: ProjectMilestone, args: argparse.Namespace
) -> MilestoneWatch | None:
    """How the run re-reads its milestone, or None when it takes the list once."""
    if not args.poll_interval:
        return None
    return MilestoneWatch(
        project=project,
        milestone_iid=milestone.iid,
        assigned_to=args.assigned_to,
        interval_s=args.poll_interval * 60,
    )


def _issues_in_scope(
    project: Project, milestone: ProjectMilestone, assigned_to: str | None
) -> list[ProjectIssue]:
    """The milestone's open issues this run is scoped to.

    What counts as an issue to take on is settled here for the startup read and for
    every re-read alike, so a narrowing of the scope cannot reach one and not the other.
    """
    issues = fetch_open_issues_for_milestone(project, milestone)
    if assigned_to:
        issues = filter_issues_assigned_to(issues, assigned_to)
    return issues


def _poll_milestone(watch: MilestoneWatch, accounted: set[int]) -> MilestonePoll:
    """Re-read the milestone for the open issues this run has not taken on.

    Anything the run has already queued, started or finished with is left out, keyed on
    issue iid. Only `merged` ends a strand successfully: `mr_closed`, `no_commits` and
    `timed_out` all leave the issue open and in the milestone, so an issue this run is
    done with would otherwise be relaunched on every poll for as long as the run lasts.
    The answer is de-duplicated against itself as well: the issues API pages by offset
    and can hand back the same record twice when the list shifts between pages, and two
    copies of one issue mean two agents on one branch.

    A read that fails answers with nothing and says so. A 5xx, a rate limit or a dropped
    connection costs the issues that read did not see until the next tick, where ending
    the run over it would cost every strand still going.
    """
    try:
        milestone = find_milestone_by_iid(watch.project, watch.milestone_iid)
        if milestone is None:
            logger.warning(
                "Milestone %d is no longer in the project", watch.milestone_iid
            )
            return MilestonePoll(read=False, issues=[])
        issues = _issues_in_scope(watch.project, milestone, watch.assigned_to)
    except API_ERRORS as e:
        logger.warning("Could not re-read the milestone's issues: %s", e)
        return MilestonePoll(read=False, issues=[])

    seen = set(accounted)
    fresh: list[ProjectIssue] = []
    for issue in issues:
        if issue.iid in seen:
            continue
        seen.add(issue.iid)
        fresh.append(issue)
    return MilestonePoll(read=True, issues=fresh)


def _reap_finished_strands(
    session: StrandSession,
    running: dict[str, StrandWindow],
    finished: dict[int, StrandOutcome],
) -> None:
    """Record how every strand that has ended ended, and free its window."""
    for status in list_strands(session.socket, session.name):
        if not (status.dead and status.window_name in running):
            continue
        del running[status.window_name]
        finished[status.issue_iid] = StrandOutcome(
            exit_code=status.exit_code,
            detail=(
                "finished"
                if status.exit_code == 0
                else f"failed (exit {status.exit_code})"
            ),
        )
        print(f"Issue #{status.issue_iid} finished (exit {status.exit_code})")
        # The outcome is recorded and the summary reads the log rather than the
        # scrollback, so the window has nothing left to hold.
        reap_strand_window(session.socket, session.name, status.window_name)


def _schedule_strands(
    project: Project,
    issues: list[ProjectIssue],
    session: StrandSession,
    args: argparse.Namespace,
    watch: MilestoneWatch | None,
) -> int:
    """Run the issues in tmux windows, at most `--parallel` of them at a time.

    With a `watch`, the milestone is re-read on its interval and whatever it has gained
    joins the queue, so the loop has no drained state to end on and runs until it is
    stopped or its session goes away. Being stopped is the ordinary end of such a run,
    so the interrupt is caught here and the summary printed on the way out.
    """
    print(
        f"\nStrands run in tmux. Attach with: "
        f"tmux -S {session.socket} attach -t {session.name}"
    )
    if watch:
        print(
            f"Re-reading the milestone every {watch.interval_s // 60} minute(s). "
            f"The run stays up until it is stopped."
        )

    # Every issue the run has taken on, in the order it took them on, which is what the
    # summary reports and what a poll compares against.
    accounted = list(issues)
    queue = list(issues)
    running: dict[str, StrandWindow] = {}
    finished: dict[int, StrandOutcome] = {}
    next_poll = time.monotonic() + watch.interval_s if watch else 0.0
    unreadable_polls = 0

    while queue or running or watch:
        try:
            # A session that has gone away -- killed by hand, or a tmux server that
            # died -- reports no window at all, so nothing would ever be marked dead
            # and the loop would poll for the life of the shell. Its end is terminal;
            # what the windows held is already in the strand logs. A probe tmux could
            # not answer is not that, and taking it for one would kill live strands.
            if session_presence(session.socket, session.name) == "absent":
                print("\nThe milestone's tmux session is gone — stopping.")
                break

            _reap_finished_strands(session, running, finished)

            if watch and time.monotonic() >= next_poll:
                next_poll = time.monotonic() + watch.interval_s
                poll = _poll_milestone(watch, {held.iid for held in accounted})
                unreadable_polls = 0 if poll.read else unreadable_polls + 1
                if unreadable_polls == UNREADABLE_POLLS_BEFORE_WARNING:
                    logger.warning(
                        "The milestone has not been read for %d polls in a row — this "
                        "run picks nothing new up until that clears",
                        unreadable_polls,
                    )
                # Silent when it picked nothing up: a line every interval for days is
                # noise in the parent's output.
                for issue in poll.issues:
                    print(f"Picked up #{issue.iid}: {issue.title}")
                    accounted.append(issue)
                    queue.append(issue)

            while queue and len(running) < args.parallel:
                issue = queue.pop(0)
                if not _still_open(project, issue):
                    print(
                        f"Issue #{issue.iid} closed while it waited — not starting it"
                    )
                    finished[issue.iid] = CLOSED_WHILE_QUEUED
                    continue
                window = _launch_strand(session, issue, args)
                if not window:
                    if not watch:
                        finished[issue.iid] = NEVER_OPENED
                        continue
                    # tmux refuses a window for reasons that pass -- a timed-out probe,
                    # a fork that failed -- and a watching run has another poll to
                    # offer the issue at, so it is forgotten rather than written off.
                    accounted = [held for held in accounted if held.iid != issue.iid]
                    continue
                running[window.window_name] = window
                # Once a strand holds a window, the shell the session was opened with
                # is not needed. Doing this before would have killed the session.
                discard_placeholder(session.socket, session.name)

            if queue or running or watch:
                time.sleep(STRAND_POLL_INTERVAL_S)
        except KeyboardInterrupt:
            # Stopping a strand mid-edit costs the agent's working time and nothing
            # else: what it committed is on the branch, what it did not is in the
            # worktree, and a later run reads both and carries on from there.
            print("\nStopped. The strands are stopped with it; their logs are kept.")
            finished.update(_stopped_outcomes(running))
            break

    return _summarize_strands(
        session, accounted, finished, {issue.iid for issue in queue}
    )


def _schedule_and_clean_up(
    project: Project,
    issues: list[ProjectIssue],
    session: StrandSession,
    args: argparse.Namespace,
    watch: MilestoneWatch | None,
) -> int:
    """Run the milestone's strands, taking the session down on the way out.

    The session does not outlive this process. A strand is an agent that commits, pushes
    and comments as itself, so one still running with nothing watching it is not a
    background job -- it is a loose end to be hunted down by hand, and it holds the
    milestone's session against the next run.

    The session is only torn down once this process has started it. Everything that can
    refuse before that -- a missing tmux, or another run whose strands are still live --
    happens outside the teardown, which would otherwise kill the session those strands
    are running in.
    """
    ensure_tmux_available()
    _clear_finished_session(session)
    _stop_on_signals()
    start_session(session.socket, session.name, session.cwd)
    try:
        return _schedule_strands(project, issues, session, args, watch)
    finally:
        kill_session(session.socket, session.name)


def cmd_milestone_implement(args: argparse.Namespace) -> None:
    """Implement every open issue in a GitLab milestone, autonomously."""
    try:
        ref = parse_milestone_url_or_id(args.milestone)
    except ValueError as e:
        logger.error("%s", e)
        sys.exit(1)
    _refuse_unrunnable_watch(args)

    repo = Repo(os.getcwd())
    gl = _get_gitlab_client_or_exit()
    project = get_project(gl, repo)
    milestone = fetch_milestone_by_ref(gl, repo, ref)
    logger.info("Milestone: %s", milestone.title)

    issues = _issues_in_scope(project, milestone, args.assigned_to)
    scope = f"milestone '{milestone.title}'"
    if args.assigned_to:
        scope = f"{scope} assigned to {args.assigned_to}"
    watch = _watch_from_args(project, milestone, args)
    _announce_work_list(issues, scope, args.parallel, bool(watch))
    if not issues and not watch:
        return

    if args.no_tmux:
        results = _implement_sequentially(project, issues, repo, args)
        for result in results:
            _report(result)
        if any(r.outcome not in AUTOPILOT_SUCCESS for r in results):
            sys.exit(1)
        return

    session = _strand_session(repo, milestone.iid)
    try:
        exit_code = _schedule_and_clean_up(project, issues, session, args, watch)
    except RuntimeError as e:
        logger.error("%s", e)
        sys.exit(1)
    except KeyboardInterrupt:
        # An interrupt during the loop is the scheduler's to report, summary and exit
        # code included. This one is from before any strand was scheduled.
        print("\nStopped before the milestone's strands were scheduled.")
        return
    if exit_code:
        sys.exit(exit_code)
