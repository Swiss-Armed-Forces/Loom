import argparse
import logging
import sys

from gitlab.v4.objects import Project, ProjectIssue

from ._common import resolve_issue_target
from .gitlab_api import API_ERRORS, branch_for_issue, find_open_mr_for_issue
from .instructions import append

logger = logging.getLogger(__name__)


def _strand_branch(project: Project, issue: ProjectIssue) -> str:
    """The branch the strand working on this issue is actually on.

    Asked of the issue's open merge request rather than recomputed from the title: the
    run takes its branch from the MR it found, and `branch_for_issue` is evaluated now,
    against a title somebody may have edited since the branch was created. The two then
    differ, the instruction lands in a directory nothing reads, and this command reports
    success. A branch opened by hand under another name does the same.
    """
    try:
        mr = find_open_mr_for_issue(project, issue)
    except API_ERRORS as e:
        logger.error("Could not read issue #%s's merge requests: %s", issue.iid, e)
        sys.exit(1)
    if mr:
        return str(mr.source_branch)

    # No MR yet means no strand yet. The name a run will give the branch is still the
    # right place to leave this, so the strand picks it up at its first agent.
    branch = branch_for_issue(issue)
    print(f"Issue #{issue.iid} has no open merge request yet.")
    return branch


def cmd_tell(args: argparse.Namespace) -> None:
    """Hand an instruction to the strand working on an issue."""
    text = " ".join(args.instruction).strip()
    if not text:
        logger.error("Nothing to say - give the instruction after the issue")
        sys.exit(1)

    target = resolve_issue_target(args.issue_number)
    branch = _strand_branch(target.project, target.issue)
    path = append(branch, text)
    print(f"Queued for the strand on {branch}:\n  {text}\n  ({path})")
    print("It goes to the next agent that run starts.")
