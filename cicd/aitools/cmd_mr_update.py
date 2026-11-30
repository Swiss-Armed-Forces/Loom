import argparse
import logging
import os
import sys

from git import Repo

from ._common import _get_mr_for_current_branch, acquire_mr_worktree
from .aitools import is_ai_cli_installed
from .branch_update import merge_target_into_branch

logger = logging.getLogger(__name__)


def cmd_mr_update(_args: argparse.Namespace) -> None:
    """Merge the MR's target branch into the current branch, resolve any conflicts, and
    push."""
    invoking_repo = Repo(os.getcwd())
    branch_name = invoking_repo.active_branch.name

    if branch_name == "main":
        logger.error("Cannot run mr-update on the main branch.")
        sys.exit(1)

    if not is_ai_cli_installed():
        logger.error("AI CLI not installed.")
        sys.exit(1)

    mr = _get_mr_for_current_branch(invoking_repo)
    # Run from the branch's own checkout, which for this command is normally the
    # invoking one, so the merge lands where it is expected.
    worktree = acquire_mr_worktree(mr, invoking_repo)
    print(f"Worktree: {worktree.path}")

    update = merge_target_into_branch(worktree, str(mr.target_branch))
    if update.up_to_date:
        print(f"Branch is already up to date with origin/{mr.target_branch}.")
        return

    if not update.pushed:
        # A half-resolved merge is left in place: it is something to finish, not
        # something to throw away.
        logger.error("%s", update.detail)
        sys.exit(1)

    print(f"{update.detail}; pushed {branch_name} to origin.")
