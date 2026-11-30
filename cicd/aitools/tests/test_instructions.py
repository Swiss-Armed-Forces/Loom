"""Unit tests for instructions handed to a strand while it is running."""

import pytest

from aitools import config
from aitools.instructions import append, apply_to_prompt, take_pending

BRANCH = "447-yara"
PROMPT = "Implement the issue."


@pytest.fixture(autouse=True)
def _state_dir(tmp_path, monkeypatch):
    """Keep the tests out of the developer's own state directory."""
    monkeypatch.setattr(config, "STATE_DIR", str(tmp_path))
    yield


class TestPendingInstructions:
    def test_written_lines_reach_the_next_prompt_in_order(self):
        append(BRANCH, "prefer the existing helper")
        append(BRANCH, "do not touch the lockfile")

        prompt = apply_to_prompt(PROMPT, BRANCH)

        assert PROMPT in prompt
        assert prompt.index("prefer the existing helper") < prompt.index(
            "do not touch the lockfile"
        )

    def test_a_prompt_is_untouched_when_nothing_was_written(self):
        assert apply_to_prompt(PROMPT, BRANCH) == PROMPT

    def test_instructions_are_handed_over_once(self):
        """They belong to the next agent run, not to every run that follows it."""
        append(BRANCH, "prefer the existing helper")
        apply_to_prompt(PROMPT, BRANCH)

        assert apply_to_prompt(PROMPT, BRANCH) == PROMPT

    def test_one_strand_does_not_read_another_s_instructions(self):
        append(BRANCH, "for the yara branch only")

        assert take_pending("439-indexing") == ""
        assert "for the yara branch only" in apply_to_prompt(PROMPT, BRANCH)
