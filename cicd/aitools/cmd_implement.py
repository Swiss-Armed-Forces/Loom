import argparse
import logging
import os
import signal
import sys
import time

from git import Repo
from gitlab.v4.objects import Project, ProjectIssue

from ._common import _get_gitlab_client_or_exit, resolve_issue_target
from .autopilot import implement_issue_autonomously
from .gitlab_api import (
    fetch_milestone_by_ref,
    fetch_open_issues_for_milestone,
    filter_issues_assigned_to,
    get_project,
    parse_milestone_url_or_id,
)
from .models import (
    AUTOPILOT_SUCCESS,
    AutopilotLimits,
    AutopilotResult,
    AutopilotSettings,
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
    session_exists,
    session_name,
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


def _summarize_strands(
    session: StrandSession,
    issues: list[ProjectIssue],
    finished: dict[int, StrandOutcome],
) -> int:
    """Report how every strand ended.

    The session is torn down by the caller whatever happens here, so what a strand
    printed is read from its log rather than from scrollback that no longer exists.
    """
    print("\n--- Milestone summary ---")
    for issue in issues:
        outcome = finished.get(issue.iid, UNREPORTED)
        print(
            f"#{issue.iid}: {outcome.detail}  "
            f"log: {log_path(session.milestone_iid, issue.iid)}"
        )

    failed = [
        issue.iid
        for issue in issues
        if finished.get(issue.iid, UNREPORTED).exit_code != 0
    ]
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


def _schedule_strands(
    issues: list[ProjectIssue], session: StrandSession, args: argparse.Namespace
) -> int:
    """Run the issues in tmux windows, at most `--parallel` of them at a time."""
    print(
        f"\nStrands run in tmux. Attach with: "
        f"tmux -S {session.socket} attach -t {session.name}"
    )

    queue = list(issues)
    running: dict[str, StrandWindow] = {}
    finished: dict[int, StrandOutcome] = {}

    while queue or running:
        # A session that has gone away -- killed by hand, or a tmux server that died --
        # reports no window at all, so nothing would ever be marked dead and the loop
        # would poll for the life of the shell. Its end is terminal; what the windows
        # held is already in the strand logs.
        if not session_exists(session.socket, session.name):
            print("\nThe milestone's tmux session is gone — stopping.")
            break

        for status in list_strands(session.socket, session.name):
            if status.dead and status.window_name in running:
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

        while queue and len(running) < args.parallel:
            issue = queue.pop(0)
            window = _launch_strand(session, issue, args)
            if not window:
                finished[issue.iid] = NEVER_OPENED
                continue
            running[window.window_name] = window
            # Once a strand holds a window, the shell the session was opened with is
            # not needed. Doing this before would have killed the session.
            discard_placeholder(session.socket, session.name)

        if queue or running:
            time.sleep(STRAND_POLL_INTERVAL_S)

    return _summarize_strands(session, issues, finished)


def _schedule_and_clean_up(
    issues: list[ProjectIssue], session: StrandSession, args: argparse.Namespace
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
        return _schedule_strands(issues, session, args)
    finally:
        kill_session(session.socket, session.name)


def cmd_milestone_implement(args: argparse.Namespace) -> None:
    """Implement every open issue in a GitLab milestone, autonomously."""
    try:
        ref = parse_milestone_url_or_id(args.milestone)
    except ValueError as e:
        logger.error("%s", e)
        sys.exit(1)

    repo = Repo(os.getcwd())
    gl = _get_gitlab_client_or_exit()
    project = get_project(gl, repo)
    milestone = fetch_milestone_by_ref(gl, repo, ref)
    logger.info("Milestone: %s", milestone.title)

    issues = fetch_open_issues_for_milestone(project, milestone)
    assigned_to = args.assigned_to
    scope = f"milestone '{milestone.title}'"
    if assigned_to:
        issues = filter_issues_assigned_to(issues, assigned_to)
        scope = f"{scope} assigned to {assigned_to}"
    if not issues:
        print(f"No open issues in {scope}.")
        return

    print(f"\nOpen issues in {scope}:")
    for issue in issues:
        print(f"  #{issue.iid}: {issue.title}")
    print(f"\nRunning {min(args.parallel, len(issues))} strand(s) at a time.")

    if args.no_tmux:
        results = _implement_sequentially(project, issues, repo, args)
        for result in results:
            _report(result)
        if any(r.outcome not in AUTOPILOT_SUCCESS for r in results):
            sys.exit(1)
        return

    session = _strand_session(repo, milestone.iid)
    try:
        exit_code = _schedule_and_clean_up(issues, session, args)
    except RuntimeError as e:
        logger.error("%s", e)
        sys.exit(1)
    except KeyboardInterrupt:
        # Stopping a strand mid-edit costs the agent's working time and nothing else:
        # what it committed is on the branch, what it did not is in the worktree, and a
        # later run reads both and carries on from there.
        print("\nStopped. The strands were stopped with it; their logs are kept.")
        return
    if exit_code:
        sys.exit(exit_code)
