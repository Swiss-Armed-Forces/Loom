"""Instructions handed to a strand while it is running.

A strand holds a tmux window for hours, and a person watching it may want to tell the
agent something the issue did not say. What is written to the strand's instructions file
is given to the next agent that run starts.

The next one, not the one already going: an agent is a subprocess that was handed its
whole prompt when it began, and there is nowhere to put a late instruction except the
run after it.

Reading the window's own stdin would be the obvious channel and is the wrong one. A tmux
pane is a terminal shared with every child the run starts -- `direnv`, `git`, the
backend itself -- and more than one reader on a terminal is a race over who receives a
keystroke, with a process left blocked on a read nobody knew it had made. A file is read
when the run chooses to read it.
"""

import fcntl
import logging
import os
from pathlib import Path

from .worktree import state_dir

logger = logging.getLogger(__name__)

INSTRUCTIONS_FILE = "instructions.md"


def instructions_path(branch: str) -> Path:
    """The file a strand on `branch` takes its instructions from."""
    directory = state_dir() / "aitools" / branch
    directory.mkdir(parents=True, exist_ok=True)
    return directory / INSTRUCTIONS_FILE


def append(branch: str, text: str) -> Path:
    """Add an instruction for the strand working on `branch`.

    Under the same lock the run takes to read the file: the writer is a person at a
    terminal and the reader is a run starting an agent, and the moment somebody is most
    likely to type an instruction is exactly while one is starting.
    """
    path = instructions_path(branch)
    with open(path, "a", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        f.write(f"{text.strip()}\n")
    return path


def take_pending(branch: str) -> str:
    """Take everything written for this branch, leaving the file empty.

    Emptied rather than removed: a person with the file open in an editor keeps writing
    to the same inode, and a run that failed between reading and clearing would
    otherwise hand the same instruction over twice.

    The read and the truncate happen under one exclusive lock, so an instruction written
    between them is not truncated away unread after `aitools tell` reported it queued.
    """
    path = instructions_path(branch)
    try:
        descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return ""
    try:
        with os.fdopen(descriptor, "r+", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            pending = f.read().strip()
            if not pending:
                return ""
            f.seek(0)
            f.truncate()
    except OSError as e:
        logger.warning("Could not take the instructions in %s: %s", path, e)
        return ""
    return pending


def apply_to_prompt(prompt: str, branch: str) -> str:
    """Add anything written for this branch to the prompt an agent is about to get."""
    pending = take_pending(branch)
    if not pending:
        return prompt
    print(f"[handing {len(pending.splitlines())} written instruction(s) to the agent]")
    return (
        f"{prompt}\n\n"
        "## Instructions from the operator\n\n"
        "These were written for this run while it was working. They come from the\n"
        "person running it and take precedence over the task description above where\n"
        "the two disagree.\n\n"
        f"{pending}\n"
    )
