"""Unit tests for keeping an MR ready while waiting for somebody to merge it.

The decisions worth covering are the ones that make a run act on a branch: whether a
thread is still owed an answer, whether the MR has stopped being mergeable in a way
merging its target back in would fix, and whether it may carry the run's approval.
"""

from unittest.mock import MagicMock

from git.exc import GitCommandError
from gitlab.exceptions import GitlabError

from aitools.autopilot import _review_already_done
from aitools.gitlab_api import mr_has_review_threads, review_threads_among
from aitools.merge_watch import (
    needs_target_merged_in,
    own_unresolved_threads,
    readiness,
    state_step,
    threads_awaiting_answer,
)

US = "loom-bot"
THEM = "ada"


def _discussion(*authors: str, resolved: bool = False) -> MagicMock:
    """A thread whose notes were written by `authors`, in order."""
    discussion = MagicMock()
    discussion.attributes = {
        "notes": [
            {
                "author": {"username": author},
                "resolvable": True,
                "resolved": resolved,
                "body": "please change this",
            }
            for author in authors
        ]
    }
    return discussion


class TestThreadsAwaitingAnswer:
    def test_a_thread_nobody_has_answered_is_owed_one(self):
        assert len(threads_awaiting_answer([_discussion(THEM)], US)) == 1

    def test_a_thread_we_replied_to_last_is_not_owed_another(self):
        """Having replied is what marks a thread dealt with, so this must not loop."""
        assert threads_awaiting_answer([_discussion(THEM, US)], US) == []

    def test_a_reviewer_answering_back_puts_the_thread_up_again(self):
        assert len(threads_awaiting_answer([_discussion(THEM, US, THEM)], US)) == 1

    def test_a_resolved_thread_is_never_owed_an_answer(self):
        assert threads_awaiting_answer([_discussion(THEM, resolved=True)], US) == []

    def test_without_a_username_no_thread_is_touched(self):
        """Every thread would look unanswered, and each poll would re-fix them all."""
        discussions = [_discussion(THEM), _discussion(THEM, US)]

        assert threads_awaiting_answer(discussions, "") == []


class TestNeedsTargetMergedIn:
    def test_a_conflict_is_fixed_by_merging_the_target_in(self):
        assert needs_target_merged_in(MagicMock(detailed_merge_status="conflict"))

    def test_a_conflict_behind_another_blocker_is_still_a_conflict(self):
        """detailed_merge_status names one blocker, and discussions outrank conflicts.

        An MR that both conflicts and has an open thread reports only the thread, so
        reading that field alone leaves the branch conflicted until somebody resolves
        the discussion -- which, for a thread this tool opened, may be never.
        """
        mr = MagicMock(
            detailed_merge_status="discussions_not_resolved",
            merge_status="cannot_be_merged",
            has_conflicts=True,
        )

        assert needs_target_merged_in(mr)

    def test_a_mergeable_mr_is_left_alone(self):
        assert not needs_target_merged_in(MagicMock(detailed_merge_status="mergeable"))

    def test_waiting_on_a_person_is_not_something_to_push_over(self):
        """An approval or an open discussion is somebody else's to clear."""
        for status in ("not_approved", "discussions_not_resolved", "ci_must_pass"):
            assert not needs_target_merged_in(
                MagicMock(detailed_merge_status=status, has_conflicts=False)
            ), status

    def test_the_coarse_status_is_read_when_there_is_no_detailed_one(self):
        mr = MagicMock(detailed_merge_status="", merge_status="cannot_be_merged")

        assert needs_target_merged_in(mr)


class TestStateStep:
    def test_a_merged_mr_ends_the_run(self):
        step = state_step(MagicMock(state="merged", iid=977))

        assert step is not None
        assert step.outcome == "merged"

    def test_a_closed_mr_ends_the_run_too(self):
        step = state_step(MagicMock(state="closed", iid=977))

        assert step is not None
        assert step.outcome == "mr_closed"

    def test_an_open_mr_leaves_the_decision_to_the_rest_of_the_step(self):
        assert state_step(MagicMock(state="opened", iid=977)) is None


class TestOwnUnresolvedThreads:
    """Threads this tool opened that nothing else will ever reach."""

    def test_our_own_unanswered_finding_is_owed_a_reply(self):
        """Nothing else reaches these: the last word is ours, so the other rule skips
        them."""
        assert len(own_unresolved_threads([_discussion(US)], US)) == 1

    def test_a_finding_we_replied_to_but_never_closed_is_still_owed(self):
        """A run stopped between the reply and the resolve leaves exactly this.

        The other rule skips these because the last word is ours, so requiring a single
        note here would leave them reachable by nothing. Resolving takes them off.
        """
        assert len(own_unresolved_threads([_discussion(US, US)], US)) == 1

    def test_a_reviewer_s_thread_is_not_ours_to_answer_this_way(self):
        assert not own_unresolved_threads([_discussion(THEM)], US)

    def test_a_resolved_finding_is_not_owed_anything(self):
        """Resolving is what ends it, which is why this cannot loop."""
        assert not own_unresolved_threads([_discussion(US, resolved=True)], US)


def _thread(resolvable: bool, resolved: bool = False) -> MagicMock:
    discussion = MagicMock()
    discussion.attributes = {
        "notes": [{"resolvable": resolvable, "resolved": resolved, "body": "x"}]
    }
    return discussion


class TestReviewThreadsAmong:
    """Whether a merge request has already been reviewed."""

    def test_a_fresh_merge_request_has_none(self):
        assert review_threads_among([]) is False

    def test_a_resolved_thread_still_counts_as_reviewed(self):
        """The pass happened; running another heaps new findings on old ones."""
        assert review_threads_among([_thread(True, True)]) is True

    def test_an_unresolved_thread_counts(self):
        assert review_threads_among([_thread(True)]) is True

    def test_a_plain_comment_is_not_a_review(self):
        """A system note or an ordinary comment is not resolvable, and not review."""
        assert review_threads_among([_thread(False)]) is False


class TestMrHasReviewThreads:
    """The same question asked of the server, paging only as far as it must."""

    @staticmethod
    def _mr_with(discussions: list[MagicMock]) -> MagicMock:
        mr = MagicMock()
        mr.discussions.list.return_value = discussions
        return mr

    def test_a_fresh_merge_request_has_none(self):
        assert mr_has_review_threads(self._mr_with([])) is False

    def test_a_review_thread_is_found(self):
        assert mr_has_review_threads(self._mr_with([_thread(True)])) is True


class TestReviewAlreadyDone:
    """Whether this run owes the MR a review pass."""

    def test_an_mr_carrying_no_threads_is_owed_one(self):
        strand = MagicMock()
        strand.mr.discussions.list.return_value = []

        assert _review_already_done(strand) is False

    def test_threads_that_cannot_be_read_count_as_reviewed(self):
        """The opposite way round from everything else here, deliberately.

        Skipping a pass costs a review; running a redundant one buries the findings
        already standing under a fresh set nobody asked for.
        """
        strand = MagicMock()
        strand.mr.discussions.list.side_effect = GitlabError("boom")

        assert _review_already_done(strand) is True


HEAD_SHA = "f00dcafef00dcafef00dcafef00dcafef00dcafe"


def _ready_mr(**overrides) -> MagicMock:
    """A merge request that meets every criterion unless an override says otherwise."""
    attributes = {
        "title": "feat(aitools): do the thing",
        "description": "# Summary\n\nIt does the thing.\n\n## Issue\n\nCloses #1\n",
        "has_conflicts": False,
        "detailed_merge_status": "mergeable",
        "sha": HEAD_SHA,
    }
    attributes.update(overrides)
    return MagicMock(**attributes)


def _settled_worktree(**overrides) -> MagicMock:
    """A checkout with no merge open, nothing uncommitted and nothing unpushed."""
    worktree = MagicMock(branch="436-tags")
    # No MERGE_HEAD: rev-parse --verify fails for a ref that is not there.
    worktree.repo.git.rev_parse.side_effect = GitCommandError("rev-parse", 1)
    worktree.repo.is_dirty.return_value = overrides.get("dirty", False)
    worktree.repo.git.rev_list.return_value = overrides.get("unpushed", "0")
    worktree.repo.head.commit.hexsha = overrides.get("head", HEAD_SHA)
    if overrides.get("merging"):
        worktree.repo.git.rev_parse.side_effect = None
    return worktree


def _green_pipeline(**overrides) -> MagicMock:
    """A pipeline that passed on the commit the MR is on."""
    return MagicMock(status=overrides.get("status", "success"), sha=HEAD_SHA)


# One review thread, so the review criterion is met by default.
REVIEWED = [_thread(True, resolved=True)]


def _readiness(mr=None, worktree=None, discussions=None, **overrides):
    """A readiness check where everything not named meets its criterion."""
    return readiness(
        mr or _ready_mr(),
        worktree or _settled_worktree(),
        REVIEWED if discussions is None else discussions,
        overrides.get("pipeline", _green_pipeline()),
    )


class TestReadiness:
    """What an MR must be before the run puts its approval on it."""

    def test_an_mr_meeting_every_criterion_is_ready(self):
        assert _readiness().ready is True

    def test_an_unreviewed_mr_is_not_ready(self):
        check = _readiness(discussions=[])

        assert check.ready is False
        assert "no AI review" in check.unmet[0]

    def test_an_open_discussion_is_enough_to_withhold_approval(self):
        check = _readiness(discussions=REVIEWED + [_thread(True)])

        assert check.ready is False

    def test_a_pipeline_that_has_not_passed_withholds_approval(self):
        """A run reaches the approval before it has ever read a pipeline."""
        for status in ("running", "failed", "pending", "canceled"):
            check = _readiness(pipeline=_green_pipeline(status=status))

            assert check.ready is False, status
            assert f"its pipeline is {status}" in check.unmet

    def test_an_mr_with_no_pipeline_read_yet_withholds_approval(self):
        check = _readiness(pipeline=None)

        assert check.ready is False
        assert "no pipeline has been read for it" in check.unmet

    def test_a_pipeline_that_passed_on_another_commit_withholds_approval(self):
        """Green on code nobody is merging says nothing about what would be."""
        check = _readiness(pipeline=MagicMock(status="success", sha="0" * 40))

        assert check.ready is False
        assert "its pipeline ran a different commit" in check.unmet

    def test_a_description_that_says_nothing_withholds_approval(self):
        check = _readiness(mr=_ready_mr(description="# Summary\n\n## Issue\n"))

        assert check.ready is False

    def test_a_branch_that_does_not_merge_withholds_approval(self):
        check = _readiness(mr=_ready_mr(has_conflicts=True))

        assert check.ready is False

    def test_a_title_that_is_not_a_commit_subject_withholds_approval(self):
        check = _readiness(mr=_ready_mr(title="Add X and port Y to Python"))

        assert check.ready is False

    def test_a_title_still_saying_draft_withholds_approval(self):
        """By far the likelier of the two, and invisible to CI while it stands."""
        check = _readiness(mr=_ready_mr(title="Draft: feat(aitools): do the thing"))

        assert check.ready is False
        assert "it still says Draft" in check.unmet[0]

    def test_an_unpushed_commit_withholds_approval(self):
        """An approval says "this is what would be merged", so it has to be."""
        check = _readiness(worktree=_settled_worktree(unpushed="2"))

        assert check.ready is False

    def test_an_open_merge_in_the_checkout_withholds_approval(self):
        check = _readiness(worktree=_settled_worktree(merging=True))

        assert check.ready is False

    def test_uncommitted_work_in_the_checkout_withholds_approval(self):
        """What is on the server is not what was worked on, so it is not approvable."""
        check = _readiness(worktree=_settled_worktree(dirty=True))

        assert check.ready is False
        assert "its checkout has uncommitted changes" in check.unmet

    def test_an_mr_behind_the_branch_head_withholds_approval(self):
        check = _readiness(mr=_ready_mr(sha="0" * 40))

        assert check.ready is False
