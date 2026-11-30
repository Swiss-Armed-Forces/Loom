"""Unit tests for how a headless agentic run is invoked and read back."""

import io
import json

from aitools.aitools import build_agent_command, consume_stream, parse_stream_event

RESULT_ERROR = (
    '{"type":"result","subtype":"error_during_execution","is_error":true,'
    '"num_turns":7,"result":"failed"}'
)
RESULT_OK = '{"type":"result","subtype":"success","is_error":false,"num_turns":3}'


class TestBuildAgentCommand:
    def test_stream_json_carries_verbose(self):
        """Claude refuses --print with stream-json unless --verbose is given too."""
        command = build_agent_command("claude", "none", "do the thing")

        assert "--output-format" in command.argv
        assert command.argv[command.argv.index("--output-format") + 1] == "stream-json"
        assert "--verbose" in command.argv
        # The prompt travels on stdin, so its size is not bounded by ARG_MAX.
        assert command.stdin_text == "do the thing"
        assert "do the thing" not in command.argv


class TestConsumeStream:
    def test_result_event_reports_the_backends_failure(self):
        transcript = io.StringIO()

        outcome = consume_stream([RESULT_ERROR], transcript)

        assert outcome.reported_error is True
        assert outcome.turns == 7
        assert RESULT_ERROR in transcript.getvalue()

    def test_a_malformed_line_does_not_end_the_run(self):
        """An undecodable line is kept and skipped: the schema is the backend's."""
        transcript = io.StringIO()

        outcome = consume_stream(["not json at all", RESULT_OK], transcript)

        assert outcome.reported_error is False
        assert outcome.turns == 3
        assert "not json at all" in transcript.getvalue()


class TestSystemEvents:
    """What a backend reports under `system`, which is mostly not a session start."""

    def test_only_an_init_is_a_session_start(self):
        event = parse_stream_event(
            json.dumps({"type": "system", "subtype": "init", "model": "opus"})
        )

        assert event.summary == "session started (opus)"

    def test_thinking_token_counts_are_not_worth_a_line(self):
        """38 of one run's 44 system events were these, every one of them logged as a
        session start."""
        event = parse_stream_event(
            json.dumps(
                {"type": "system", "subtype": "thinking_tokens", "estimated_tokens": 12}
            )
        )

        assert event.summary == ""

    def test_a_background_task_says_what_it_is(self):
        event = parse_stream_event(
            json.dumps(
                {
                    "type": "system",
                    "subtype": "task_started",
                    "is_backgrounded": True,
                    "description": "run the backend tests",
                }
            )
        )

        assert "run the backend tests" in event.summary
        assert "background" in event.summary


class TestRateLimitEvents:
    """The quota the backend is spending, which otherwise arrives as a bare exit
    code."""

    def test_a_warning_reports_the_window_and_the_share_used(self):
        event = parse_stream_event(
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {
                        "status": "allowed_warning",
                        "rateLimitType": "five_hour",
                        "utilization": 0.91,
                    },
                }
            )
        )

        assert "five-hour" in event.summary
        assert "91%" in event.summary

    def test_an_unremarkable_allowance_is_not_worth_a_line(self):
        event = parse_stream_event(
            json.dumps(
                {
                    "type": "rate_limit_event",
                    "rate_limit_info": {
                        "status": "allowed",
                        "rateLimitType": "five_hour",
                    },
                }
            )
        )

        assert event.summary == ""
