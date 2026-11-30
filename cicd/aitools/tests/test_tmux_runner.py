"""Unit tests for running a milestone's strands in tmux windows."""

from aitools.models import StrandCommandSpec
from aitools.tmux_runner import live_strands, parse_strand_statuses, strand_command

LISTING = """issue-461 0
issue-462 1 0
issue-463 1 1
scratch 1 0
"""


class TestParseStrandStatuses:
    def test_dead_panes_report_how_their_command_exited(self):
        statuses = {
            status.issue_iid: status for status in parse_strand_statuses(LISTING)
        }

        assert set(statuses) == {461, 462, 463}
        assert statuses[461].dead is False
        assert statuses[462].dead is True
        assert statuses[462].exit_code == 0
        assert statuses[463].exit_code == 1


class TestLiveStrands:
    def test_only_running_strands_hold_a_session(self):
        assert live_strands(parse_strand_statuses(LISTING)) == [461]


class TestStrandCommand:
    """How a strand inherits the caps and switches the milestone run was given.

    A flag dropped here is silent: every strand runs with the default instead, and it
    surfaces hours later as agents behaving in a way nobody asked for.
    """

    def test_every_setting_reaches_the_strand_s_argv(self):
        argv = strand_command(
            "/src/loom",
            461,
            StrandCommandSpec(
                backend="claude",
                model="opus",
                max_fix_rounds=3,
                timeout_minutes=90,
                review=False,
                resume=False,
            ),
        )

        assert argv[:3] == ["direnv", "exec", "/src/loom"]
        assert argv[-8:] == [
            "implement",
            "461",
            "--max-fix-rounds",
            "3",
            "--timeout-minutes",
            "90",
            "--no-review",
            "--no-resume",
        ]
        assert argv[argv.index("--backend") + 1] == "claude"
        assert argv[argv.index("--model") + 1] == "opus"

    def test_the_defaults_add_no_switch_of_their_own(self):
        """`--no-review` or `--no-resume` smuggled in here would turn them off for every
        strand of a run that asked for neither."""
        argv = strand_command(
            "/src/loom",
            462,
            StrandCommandSpec(
                backend="claude",
                model="none",
                max_fix_rounds=5,
                timeout_minutes=240,
                review=True,
                resume=True,
            ),
        )

        assert "--no-review" not in argv
        assert "--no-resume" not in argv
        # "none" means "whatever the backend defaults to", not a model called none.
        assert "--model" not in argv
