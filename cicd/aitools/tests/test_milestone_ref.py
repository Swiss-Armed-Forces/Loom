"""Tests for resolving a milestone reference and picking the issues to work on."""

from unittest.mock import MagicMock

from aitools.gitlab_api import (
    filter_issues_assigned_to,
    find_milestone_by_iid,
    parse_milestone_url_or_id,
)
from aitools.mr_metadata import (
    ensure_assignee,
    ensure_mr_milestone,
)


def _project(milestones: list[MagicMock]) -> MagicMock:
    project = MagicMock()
    project.milestones.list.return_value = milestones
    return project


def test_url_number_is_the_iid() -> None:
    ref = parse_milestone_url_or_id(
        "https://gitlab.com/group/sub/loom/-/milestones/11#tab-issues"
    )
    assert ref.project_path == "group/sub/loom"
    assert ref.milestone_iid == 11


def test_lookup_matches_iid_not_global_id() -> None:
    sova = MagicMock(id=7765424, iid=11, title="1.7.0")
    other = MagicMock(id=11, iid=2, title="other")

    project = _project([other, sova])

    assert find_milestone_by_iid(project, 11) is sova
    assert find_milestone_by_iid(project, 99) is None


def _issue(iid: int, *usernames: str) -> MagicMock:
    issue = MagicMock(iid=iid)
    issue.assignees = [
        {"username": name, "id": index} for index, name in enumerate(usernames)
    ]
    return issue


def test_an_issue_matches_on_any_of_its_assignees() -> None:
    """GitLab's singular `assignee` is only the first of them."""
    shared = _issue(441, "ada", "grace")
    other = _issue(442, "ada")
    unassigned = _issue(443)

    picked = filter_issues_assigned_to([shared, other, unassigned], "grace")

    assert [issue.iid for issue in picked] == [441]


def test_the_username_may_be_written_as_it_is_elsewhere_in_gitlab() -> None:
    """Usernames are unique without regard to case, and `@name` is how one is
    written."""
    issue = _issue(447, "Ada")

    assert filter_issues_assigned_to([issue], "@ada") == [issue]


def test_a_username_nobody_is_assigned_picks_nothing() -> None:
    """A typo must implement nothing rather than everything."""
    assert filter_issues_assigned_to([_issue(447, "ada")], "adda") == []


def _milestone_holder(milestone_id: int | None) -> MagicMock:
    holder = MagicMock(iid=447)
    holder.milestone = {"id": milestone_id, "iid": 11} if milestone_id else None
    return holder


def test_an_mr_with_no_milestone_is_put_in_its_issue_s() -> None:
    """An MR created through the API inherits nothing from the issue it closes."""
    mr = _milestone_holder(None)

    assert ensure_mr_milestone(mr, _milestone_holder(7765424)) is True
    # The project-wide id, not the iid the milestone's URL and board are numbered by.
    assert mr.milestone_id == 7765424
    mr.save.assert_called_once()


def test_an_mr_already_in_the_right_milestone_is_left_alone() -> None:
    mr = _milestone_holder(7765424)

    assert ensure_mr_milestone(mr, _milestone_holder(7765424)) is False
    mr.save.assert_not_called()


def test_an_issue_with_no_milestone_moves_nothing() -> None:
    mr = _milestone_holder(None)

    assert ensure_mr_milestone(mr, _milestone_holder(None)) is False
    mr.save.assert_not_called()


def _mr_with_assignees(*ids: int) -> MagicMock:
    mr = MagicMock(iid=977)
    mr.assignees = [{"id": i, "username": f"user{i}"} for i in ids]
    return mr


def test_the_run_s_user_is_added_to_the_assignees() -> None:
    mr = _mr_with_assignees()

    assert ensure_assignee(mr, 42) is True
    assert mr.assignee_ids == [42]
    mr.save.assert_called_once()


def test_whoever_is_already_assigned_keeps_their_place() -> None:
    """A person assigned by hand is assigned for a reason."""
    mr = _mr_with_assignees(7)

    assert ensure_assignee(mr, 42) is True
    assert mr.assignee_ids == [7, 42]


def test_an_mr_already_assigned_to_the_run_is_left_alone() -> None:
    mr = _mr_with_assignees(7, 42)

    assert ensure_assignee(mr, 42) is False
    mr.save.assert_not_called()


def test_an_unreadable_user_assigns_nobody() -> None:
    mr = _mr_with_assignees(7)

    assert ensure_assignee(mr, None) is False
    mr.save.assert_not_called()


def test_an_issue_is_assigned_the_same_way_as_a_merge_request() -> None:
    """`--assigned-to` reads this, so an issue nothing assigns is invisible to it."""
    issue = MagicMock(iid=89)
    issue.assignees = [{"id": 7, "username": "ada"}]

    assert ensure_assignee(issue, 42) is True
    assert issue.assignee_ids == [7, 42]
