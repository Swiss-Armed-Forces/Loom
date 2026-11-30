"""Running one autonomous strand per tmux window.

The session lives on a socket of its own rather than on the user's tmux server. A strand
needs GITLAB_TOKEN, and both `new-window -e VAR=value` and `set-environment` would put
that credential on a command line visible in `ps`; a server started from this process
inherits the environment wholesale instead. It also means `$TMUX` never matters — the
windows are only ever created detached, and nothing here attaches to one.
"""

import logging
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from .models import (
    SessionPresence,
    StrandCommandSpec,
    StrandSession,
    StrandStatus,
    StrandWindow,
    TmuxOutcome,
)
from .worktree import state_dir

logger = logging.getLogger(__name__)

TMUX_TIMEOUT_S = 10
STRAND_POLL_INTERVAL_S = 10
WINDOW_PREFIX = "issue-"
# The window tmux opens a session with, which holds nothing but a shell.
PLACEHOLDER_WINDOW = "placeholder"


def ensure_tmux_available() -> None:
    """Raise when tmux is missing, naming what needs installing."""
    if not shutil.which("tmux"):
        raise RuntimeError(
            "tmux is required to run implementation strands — install it, or run "
            "`aitools implement <issue>` one issue at a time"
        )


def _run_tmux(socket: str, *arguments: str) -> TmuxOutcome:
    """Run one tmux command against our socket, reporting whether it ran at all."""
    try:
        result = subprocess.run(
            ["tmux", "-S", socket, *arguments],
            capture_output=True,
            text=True,
            timeout=TMUX_TIMEOUT_S,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("tmux %s failed: %s", " ".join(arguments), e)
        return TmuxOutcome(ran=False, returncode=None, stdout="")
    if result.returncode != 0:
        logger.debug(
            "tmux %s exited %s: %s",
            " ".join(arguments),
            result.returncode,
            result.stderr.strip(),
        )
    return TmuxOutcome(ran=True, returncode=result.returncode, stdout=result.stdout)


def _tmux(socket: str, *arguments: str) -> str | None:
    """Run one tmux command against our socket, returning its output."""
    outcome = _run_tmux(socket, *arguments)
    if not outcome.ran or outcome.returncode != 0:
        return None
    return outcome.stdout


def socket_path(milestone_iid: int) -> str:
    """The tmux socket this milestone's session lives on."""
    runtime = os.getenv("XDG_RUNTIME_DIR") or tempfile.gettempdir()
    return str(Path(runtime) / f"aitools-milestone-{milestone_iid}.sock")


def session_name(milestone_iid: int) -> str:
    """The tmux session name for a milestone's strands."""
    return f"milestone-{milestone_iid}"


def window_name(issue_iid: int) -> str:
    """The tmux window name for one issue's strand."""
    return f"{WINDOW_PREFIX}{issue_iid}"


def log_path(milestone_iid: int, issue_iid: int) -> Path:
    """Where a strand's console output is written."""
    directory = state_dir() / "aitools-logs" / f"milestone-{milestone_iid}"
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{window_name(issue_iid)}.log"


def session_presence(socket: str, session: str) -> SessionPresence:
    """Whether the session is on our socket, or "unknown" when tmux could not answer.

    `has-session` exiting non-zero is tmux saying the session is gone. A probe that
    timed out or could not be spawned says nothing about the session, and a caller that
    takes it for an absence tears down strands that are still working.
    """
    outcome = _run_tmux(socket, "has-session", "-t", session)
    if not outcome.ran:
        return "unknown"
    return "present" if outcome.returncode == 0 else "absent"


def session_exists(socket: str, session: str) -> bool:
    """Whether the session is already running on our socket."""
    return session_presence(socket, session) == "present"


def start_session(socket: str, session: str, cwd: str) -> None:
    """Start the detached session that holds this milestone's strands."""
    _tmux(
        socket, "new-session", "-d", "-s", session, "-n", PLACEHOLDER_WINDOW, "-c", cwd
    )
    # A finished window keeps its scrollback and reports how its command exited, which
    # is how a strand's outcome is read back.
    _tmux(socket, "set-option", "-t", session, "remain-on-exit", "on")


def discard_placeholder(socket: str, session: str) -> None:
    """Close the shell a session is necessarily opened with.

    tmux has no session without a window, so one exists before any strand does. It is
    closed once a strand's window has taken its place rather than before: killing a
    session's last window takes the session with it. Calling this again is a no-op.
    """
    _tmux(socket, "kill-window", "-t", f"{session}:{PLACEHOLDER_WINDOW}")


def strand_command(
    devenv_root: str, issue_iid: int, spec: StrandCommandSpec
) -> list[str]:
    """The command one strand window runs.

    It enters the devenv environment explicitly: the tmux server was started from this
    process but has no reason to carry a PATH that resolves the repository's own tools.
    """
    argv = ["direnv", "exec", devenv_root, sys.executable, "-m", "cicd.aitools"]
    argv += ["--backend", spec.backend]
    if spec.model != "none":
        argv += ["--model", spec.model]
    argv += ["implement", str(issue_iid)]
    argv += ["--max-fix-rounds", str(spec.max_fix_rounds)]
    argv += ["--timeout-minutes", str(spec.timeout_minutes)]
    if not spec.review:
        argv.append("--no-review")
    if not spec.resume:
        argv.append("--no-resume")
    return argv


def start_strand(
    session: StrandSession,
    issue_iid: int,
    command: list[str],
    strand_log: Path,
) -> StrandWindow | None:
    """Open a window running one issue's strand, logging what it prints.

    None when tmux opened no window. Handing back a window that does not exist leaves
    the scheduler waiting for it to report an exit it can never report, and the queue
    draining into a session that is not running any of it.
    """
    name = window_name(issue_iid)
    target = f"{session.name}:{name}"
    opened = _tmux(
        session.socket, "new-window", "-d", "-n", name, "-c", session.cwd, *command
    )
    if opened is None:
        return None
    # tmux otherwise renames a window after the process running in it, and the target
    # above stops resolving.
    _tmux(session.socket, "set-option", "-w", "-t", target, "automatic-rename", "off")
    _tmux(session.socket, "set-option", "-w", "-t", target, "remain-on-exit", "on")
    _tmux(session.socket, "pipe-pane", "-o", "-t", target, f"cat >> {strand_log}")
    return StrandWindow(issue_iid=issue_iid, window_name=name)


def parse_strand_statuses(listing: str) -> list[StrandStatus]:
    """Decode `list-panes -F '#{window_name} #{pane_dead} #{pane_dead_status}'`."""
    statuses: list[StrandStatus] = []
    for line in listing.splitlines():
        fields = line.split()
        if len(fields) < 2 or not fields[0].startswith(WINDOW_PREFIX):
            continue
        name = fields[0]
        try:
            issue_iid = int(name[len(WINDOW_PREFIX) :])
        except ValueError:
            continue
        dead = fields[1] == "1"
        exit_code: int | None = None
        if len(fields) > 2 and fields[2]:
            try:
                exit_code = int(fields[2])
            except ValueError:
                exit_code = None
        statuses.append(
            StrandStatus(
                issue_iid=issue_iid,
                window_name=name,
                dead=dead,
                exit_code=exit_code,
            )
        )
    return statuses


def live_strands(statuses: list[StrandStatus]) -> list[int]:
    """The issues whose strand windows are still running.

    Only windows named for an issue are counted, so an empty answer means the previous
    run is over however many windows the session still holds.
    """
    return sorted(status.issue_iid for status in statuses if not status.dead)


def list_strands(socket: str, session: str) -> list[StrandStatus]:
    """The live state of every strand window in the session."""
    listing = _tmux(
        socket,
        "list-panes",
        "-s",
        "-t",
        session,
        "-F",
        "#{window_name} #{pane_dead} #{pane_dead_status}",
    )
    return parse_strand_statuses(listing) if listing else []


def reap_strand_window(socket: str, session: str, name: str) -> None:
    """Close a finished strand's window, leaving the session's last one standing.

    `remain-on-exit` keeps a dead window, its pane and its scrollback for as long as the
    server runs, and a watching run has no drained state to free them at. Killing a
    session's last window takes the session with it, so one window is always left.
    """
    listing = _tmux(socket, "list-windows", "-t", session, "-F", "#{window_id}")
    if not listing or len(listing.split()) <= 1:
        return
    _tmux(socket, "kill-window", "-t", f"{session}:{name}")


def kill_session(socket: str, session: str) -> None:
    """Tear the session down, discarding every window's scrollback with it."""
    _tmux(socket, "kill-session", "-t", session)
