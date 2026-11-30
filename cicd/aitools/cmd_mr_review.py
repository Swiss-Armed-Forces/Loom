import argparse
import json
import logging
import os
import tempfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from git import Repo
from git.exc import GitCommandError
from gitlab.v4.objects import ProjectMergeRequest, ProjectMergeRequestDiscussion

from ._common import (
    _ask,
    _get_gitlab_client_or_exit,
    acquire_mr_worktree,
    resolve_mr_from_args_or_branch,
)
from .aitools import generate_discussion_reply, run_agent
from .branch_update import push_branch, refresh_for_change
from .git_helpers import get_branch_diff, resolve_diff_range
from .gitlab_api import (
    extract_discussion_location,
    post_discussion_reply,
    post_review_comment,
    resolve_discussion,
)
from .models import (
    AgentRun,
    BranchWorktree,
    DiffRange,
    ReviewComment,
    ReviewCycleResult,
    ReviewFindings,
)
from .prompts import build_mr_fix_prompt, build_mr_review_prompt

logger = logging.getLogger(__name__)

# How a reply to one finding is written, so a caller can supply one that needs no model.
ReplyWriter = Callable[[ProjectMergeRequestDiscussion, str, Repo], str | None]

# How many replies are written at once. Each is a separate backend process carrying the
# whole branch diff, and they are independent of one another, so writing them one after
# another leaves the run's poll loop making no progress for the sum of their timeouts.
REPLY_WRITERS = 4

# What a reviewer's thread is told when the agent handed every open thread made no code
# change. A model asked to say "what changed" would describe a change that was never
# made, and a thread left unanswered is handed to a fresh agent every poll for the life
# of the merge request.
NOTHING_CHANGED_REPLY = (
    "An automated run gave this thread to its agent and no code change came out of it. "
    "The thread is left open: reply here if it still needs something."
)


def _read_comment_files(comments_dir: str) -> list[ReviewComment]:
    """Read and parse all JSON comment files written by AI."""
    if not os.path.isdir(comments_dir):
        logger.warning("Comments directory not found: %s", comments_dir)
        return []

    comments: list[ReviewComment] = []
    for filename in sorted(os.listdir(comments_dir)):
        if not filename.endswith(".json"):
            continue
        filepath = os.path.join(comments_dir, filename)
        try:
            with open(filepath, encoding="utf-8") as f:
                content = f.read().strip()
            # Strip the outer markdown code fence in case AI wrapped the JSON.
            # Only the first and last lines are removed to avoid corrupting inner
            # fences that appear inside JSON string values.
            if content.startswith("```"):
                lines = content.splitlines()
                content = "\n".join(lines[1:-1]).strip()
            data = json.loads(content)
            comments.append(
                ReviewComment(
                    file=data.get("file"),
                    line=int(data["line"]) if data.get("line") is not None else None,
                    severity=data.get("severity", "Low"),
                    body=data.get("body", ""),
                    context=data.get("context"),
                )
            )
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("Failed to parse comment file %s: %s", filename, e)

    return comments


def _print_comment(i: int, total: int, comment: ReviewComment) -> None:
    """Print a single review comment with its context snippet."""
    location = f"{comment.file}:{comment.line}" if comment.file else "(general comment)"
    print(f"\n{'─' * 60}")
    print(f"[{i}/{total}] {comment.severity} — {location}")
    if comment.context:
        print()
        for line in comment.context.splitlines():
            print(f"  {line}")
    print()
    print(comment.body)


def _review_comments_interactively(
    mr: ProjectMergeRequest, comments: list[ReviewComment]
) -> None:
    """Show each comment with context and ask individually whether to post it."""
    posted = 0
    for i, comment in enumerate(comments, 1):
        _print_comment(i, len(comments), comment)
        print()
        answer = _ask("Post this comment? [Y/n]: ")
        if answer in ("", "y"):
            post_review_comment(mr, comment)
            posted += 1
            logger.info("Posted comment %d/%d", i, len(comments))
        else:
            logger.info("Skipped comment %d/%d", i, len(comments))

    print(f"\nPosted {posted}/{len(comments)} comment(s) to MR !{mr.iid}.")


def _format_comments_for_fix(comments: list[ReviewComment]) -> str:
    """Format AI review findings into a text block suitable for the fix prompt."""
    lines = []
    for i, comment in enumerate(comments, 1):
        location = f"{comment.file}:{comment.line}" if comment.file else "(general)"
        lines.append(f"## Finding {i} [{comment.severity}] — {location}")
        if comment.context:
            lines.append("")
            lines.append("```")
            lines.append(comment.context)
            lines.append("```")
        lines.append("")
        lines.append(comment.body)
        lines.append("")
    return "\n".join(lines)


def post_all_review_comments(
    mr: ProjectMergeRequest, comments: list[ReviewComment]
) -> list[ProjectMergeRequestDiscussion]:
    """Post every finding to the MR and return the threads they opened."""
    threads = [post_review_comment(mr, comment) for comment in comments]
    print(f"Posted {len(threads)} comment(s) to MR !{mr.iid}.")
    return threads


def write_replies(
    threads: list[ProjectMergeRequestDiscussion],
    repo: Repo,
    diff: str,
    writer: ReplyWriter,
) -> list[str | None]:
    """Write one reply per thread, several at a time, in the order given.

    Each reply is a model call carrying the whole branch diff and none of them depends
    on another, so they are written concurrently: run in series, twenty findings hold
    the poll loop for the sum of twenty timeouts while the pipeline goes unread.
    """
    if not threads:
        return []
    with ThreadPoolExecutor(max_workers=REPLY_WRITERS) as executor:
        return list(executor.map(lambda thread: writer(thread, diff, repo), threads))


def answer_fixed_findings(
    threads: list[ProjectMergeRequestDiscussion],
    repo: Repo,
    diff: str,
    writer: ReplyWriter = generate_discussion_reply,
) -> int:
    """Say what was done about each finding, then close its thread.

    These are threads this tool opened and this tool addressed, so closing them is not
    closing anybody else's: it leaves an MR whose open threads are the ones a person
    still has something to say about.

    A thread whose reply cannot be written is left open rather than silently resolved —
    an unexplained resolution is worse than an unanswered finding — and the reply is
    posted before the thread closes, for the same reason.
    """
    # A thread already carrying our reply is owed only the resolve: a run stopped
    # between the two leaves it here, and replying again would stack answers.
    owed = [
        index
        for index, thread in enumerate(threads)
        if len(thread.attributes.get("notes") or []) <= 1
    ]
    written = dict(
        zip(owed, write_replies([threads[i] for i in owed], repo, diff, writer))
    )

    resolved = 0
    for index, thread in enumerate(threads):
        if index in written:
            reply = written[index]
            if not reply:
                logger.warning(
                    "No reply could be written for %s — leaving it open",
                    extract_discussion_location(thread),
                )
                continue
            post_discussion_reply(thread, reply)
        if resolve_discussion(thread):
            resolved += 1
    print(f"Answered {len(threads)} finding(s), resolved {resolved}.")
    return resolved


def acknowledge_review_threads(
    threads: list[ProjectMergeRequestDiscussion],
    repo: Repo,
    diff: str,
    committed: bool,
    writer: ReplyWriter = generate_discussion_reply,
) -> int:
    """Answer a reviewer's threads, leaving each of them open for them to close.

    A reply is what marks a thread dealt with -- the threads a run acts on are the ones
    whose last word is somebody else's -- so a thread the run never answers goes back on
    that list every poll and is handed to a fresh agent each time, for the life of the
    merge request. Resolving is not ours to do: a reviewer's thread stays open until
    they are satisfied.

    `committed` says whether the agent that was given these threads changed anything.
    When it did not, the reply says exactly that rather than being written by a model
    with no change to describe.
    """
    replies = (
        write_replies(threads, repo, diff, writer)
        if committed
        else [NOTHING_CHANGED_REPLY] * len(threads)
    )
    answered = 0
    for thread, reply in zip(threads, replies):
        if not reply:
            logger.warning(
                "No reply could be written for %s — leaving it unanswered",
                extract_discussion_location(thread),
            )
            continue
        post_discussion_reply(thread, reply)
        answered += 1
    if threads:
        print(f"Replied to {answered}/{len(threads)} reviewer thread(s).")
    return answered


def _fix_from_comments(
    mr: ProjectMergeRequest,
    comments: list[ReviewComment],
    worktree: BranchWorktree,
    diff_range: DiffRange,
) -> AgentRun:
    """Run an AI agent to fix all review findings."""
    print(f"\nRunning fix agent for {len(comments)} finding(s)...")
    refresh_for_change(worktree, str(mr.target_branch))
    with tempfile.TemporaryDirectory(
        prefix=".loom_mrfix_", dir=worktree.path
    ) as context_dir:
        with open(
            os.path.join(context_dir, "review_comments.txt"), "w", encoding="utf-8"
        ) as f:
            f.write(_format_comments_for_fix(comments))
        with open(os.path.join(context_dir, "branch.diff"), "w", encoding="utf-8") as f:
            f.write(
                get_branch_diff(
                    worktree.repo,
                    diff_range.ref,
                    mr.target_branch,
                    diff_range=diff_range,
                )
            )
        prompt = build_mr_fix_prompt(mr, context_dir)
        return run_agent(prompt, worktree, "mr-review-fix")


def collect_review_comments(
    mr: ProjectMergeRequest, worktree: BranchWorktree
) -> ReviewFindings:
    """Run the review agent over the MR branch and parse its findings."""
    with tempfile.TemporaryDirectory(
        prefix=".loom_mrreview_", dir=worktree.path
    ) as context_dir:
        comments_dir = os.path.join(context_dir, "comments")
        os.makedirs(comments_dir)

        diff_range = resolve_diff_range(worktree.repo, "HEAD", mr.target_branch)
        with open(os.path.join(context_dir, "branch.diff"), "w", encoding="utf-8") as f:
            f.write(
                get_branch_diff(
                    worktree.repo, "HEAD", mr.target_branch, diff_range=diff_range
                )
            )

        prompt = build_mr_review_prompt(mr, context_dir, comments_dir, diff_range)
        run = run_agent(prompt, worktree, "mr-review")

        comments = _read_comment_files(comments_dir)

    return ReviewFindings(comments=comments, diff_range=diff_range, run_ok=run.ok)


def run_review_cycle(
    mr: ProjectMergeRequest,
    worktree: BranchWorktree,
    post_comments: bool,
    fix: bool,
) -> ReviewCycleResult:
    """Review the MR, post the findings as inline comments, then fix them.

    The branch has to be checked out in `worktree`: the fix agent commits there.
    """
    findings = collect_review_comments(mr, worktree)
    if not findings.comments:
        return ReviewCycleResult(
            comments_found=0, comments_posted=0, fixed=False, commits_pushed=0
        )

    threads = post_all_review_comments(mr, findings.comments) if post_comments else []
    if not fix:
        return ReviewCycleResult(
            comments_found=len(findings.comments),
            comments_posted=len(threads),
            fixed=False,
            commits_pushed=0,
            comments_resolved=0,
        )

    _fix_from_comments(mr, findings.comments, worktree, findings.diff_range)
    try:
        ahead = list(worktree.repo.iter_commits(f"origin/{worktree.branch}..HEAD"))
    except GitCommandError:
        ahead = []
    if ahead:
        push_branch(worktree)
        print(f"Pushed {len(ahead)} review-fix commit(s) to {worktree.branch}")

    # A fix agent that committed nothing has nothing to report, and the findings stay
    # open for a person to judge rather than being answered and closed on no evidence.
    resolved = 0
    if ahead and threads:
        resolved = answer_fixed_findings(
            threads,
            worktree.repo,
            get_branch_diff(
                worktree.repo,
                findings.diff_range.ref,
                mr.target_branch,
                diff_range=findings.diff_range,
            ),
        )

    return ReviewCycleResult(
        comments_found=len(findings.comments),
        comments_posted=len(threads),
        fixed=True,
        commits_pushed=len(ahead),
        comments_resolved=resolved,
    )


def cmd_mr_review(args: argparse.Namespace) -> None:
    """Run a multi-agent AI review of the current MR and post findings as comments."""
    repo = Repo(os.getcwd())
    gl = _get_gitlab_client_or_exit()
    mr = resolve_mr_from_args_or_branch(gl, args, repo)
    worktree = acquire_mr_worktree(mr, repo)
    print(f"Worktree: {worktree.path}")

    findings = collect_review_comments(mr, worktree)

    if not findings.comments:
        if not findings.run_ok:
            logger.warning(
                "The review agent did not complete, so it found nothing to report"
            )
            return
        print(f"\nReview complete. No issues found in MR !{mr.iid}.")
        if not args.fix:
            answer = _ask(f"Approve MR !{mr.iid}? [Y/n]: ")
            if answer in ("", "y"):
                mr.approve()
                print(f"Approved MR !{mr.iid}.")
        return

    print(f"\nFound {len(findings.comments)} review comment(s) for MR !{mr.iid}.")
    if args.fix:
        _fix_from_comments(mr, findings.comments, worktree, findings.diff_range)
    else:
        _review_comments_interactively(mr, findings.comments)
