"""What a run records on an issue or a merge request besides its code.

The milestone it belongs to, the people it is assigned to, and the approval that says it
is ready. Each is checked on every run rather than written once: an MR opened before a
rule existed, or moved by hand since, is put back where it belongs.
"""

import logging

from gitlab.exceptions import GitlabError
from gitlab.v4.objects import Project, ProjectIssue, ProjectMergeRequest

from .gitlab_api import API_ERRORS

logger = logging.getLogger(__name__)

# The projects whose approval API has already refused this process. Whether an author
# may approve their own merge request is a project setting, and every merge request a
# run opens is authored by the user it runs as -- so one refusal settles it for the rest
# of the run, and asking again each poll is a failing request and a warning line every
# time for as long as the MR stays open.
APPROVAL_REFUSED_BY: set[int] = set()


def current_user_id(project: Project) -> int | None:
    """The id of the user the API token belongs to, None when it will not say.

    The id rather than the name, because assigning a merge request is done by id.
    """
    try:
        gl = project.manager.gitlab
        gl.auth()
        user = getattr(gl, "user", None)
        return int(user.id) if user else None
    except (GitlabError, AttributeError, TypeError, ValueError) as e:
        logger.warning("Could not read the authenticated user: %s", e)
        return None


def _assignee_ids(holder: ProjectIssue | ProjectMergeRequest) -> list[int]:
    """The ids already assigned to an issue or a merge request."""
    return [
        int(entry["id"])
        for entry in getattr(holder, "assignees", None) or []
        if isinstance(entry, dict) and entry.get("id")
    ]


def ensure_assignee(
    holder: ProjectIssue | ProjectMergeRequest, user_id: int | None
) -> bool:
    """Put the run's own user among the assignees, reporting whether it had to.

    Added to whoever is already there rather than replacing them: a person assigned by
    hand is assigned for a reason, and a run that took their place would be quietly
    reassigning their work to itself.
    """
    if user_id is None:
        return False
    current = _assignee_ids(holder)
    if user_id in current:
        return False
    holder.assignee_ids = current + [user_id]
    holder.save()
    logger.info("Assigned #%s to the user this run speaks as", holder.iid)
    return True


def _milestone_id(holder: ProjectIssue | ProjectMergeRequest) -> int | None:
    """The global id of whatever milestone an issue or MR is in, if any."""
    milestone = getattr(holder, "milestone", None)
    if not isinstance(milestone, dict):
        return None
    identifier = milestone.get("id")
    return int(identifier) if identifier else None


def ensure_mr_milestone(mr: ProjectMergeRequest, issue: ProjectIssue) -> bool:
    """Put the MR in its issue's milestone, reporting whether it had to be moved.

    An MR created through the API inherits nothing from the issue it closes, so without
    this a milestone's board shows the issues being worked and none of the merge
    requests doing the work.

    GitLab takes `milestone_id` as the project-wide id, not the iid its URL and board
    are numbered by -- the two are different numbers for the same milestone, and the iid
    is silently accepted as some other milestone's id or none at all.
    """
    wanted = _milestone_id(issue)
    if wanted is None or wanted == _milestone_id(mr):
        return False
    mr.milestone_id = wanted
    mr.save()
    logger.info("Put MR !%s in the milestone of issue #%s", mr.iid, issue.iid)
    return True


def mr_approved_by(mr: ProjectMergeRequest, username: str) -> bool:
    """Whether `username` already carries an approval on this MR."""
    try:
        approved_by = mr.approvals.get().approved_by or []
    except API_ERRORS as e:
        logger.warning("Could not read approvals on MR !%s: %s", mr.iid, e)
        return False
    return any(
        entry.get("user", {}).get("username") == username for entry in approved_by
    )


def approve_mr(mr: ProjectMergeRequest, username: str) -> bool:
    """Approve the MR unless this user already has, reporting whether that changed.

    The approval is what a person reads to find the merge requests worth merging, so it
    is only ever put on a branch this run has nothing left to do to.

    A project that forbids an author approving their own merge request refuses this, and
    every merge request a run opens is authored by the user it runs as -- so the refusal
    is remembered against the project and reported once rather than retried every poll.
    """
    project_id = int(getattr(mr, "project_id", 0) or 0)
    if not username or project_id in APPROVAL_REFUSED_BY:
        return False
    if mr_approved_by(mr, username):
        return False
    try:
        mr.approve()
    except API_ERRORS as e:
        logger.warning(
            "Could not approve MR !%s, and this run will not ask again (a project may "
            "forbid an author approving their own merge request): %s",
            mr.iid,
            e,
        )
        APPROVAL_REFUSED_BY.add(project_id)
        return False
    logger.info("Approved MR !%s", mr.iid)
    return True


def revoke_mr_approval(mr: ProjectMergeRequest, username: str) -> bool:
    """Take this user's approval off the MR, reporting whether that changed anything.

    An approval left on a branch that has since moved says a pipeline passed on code
    nobody has built, which is worse than no approval at all.
    """
    if not username or not mr_approved_by(mr, username):
        return False
    try:
        mr.unapprove()
    except API_ERRORS as e:
        logger.warning("Could not revoke approval on MR !%s: %s", mr.iid, e)
        return False
    logger.info("Revoked approval on MR !%s", mr.iid)
    return True


def current_username(project: Project) -> str:
    """The username the API token belongs to, empty when the server will not say.

    A run compares this against who spoke last in a review thread, so an empty answer
    costs it the ability to tell its own replies from a reviewer's. A CI job token is
    the case that returns one: it authenticates requests without belonging to a user.
    """
    try:
        gl = project.manager.gitlab
        gl.auth()
        user = getattr(gl, "user", None)
        return str(user.username) if user else ""
    except (GitlabError, AttributeError) as e:
        logger.warning("Could not read the authenticated user: %s", e)
        return ""
