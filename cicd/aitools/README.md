# `aitools` — the AI developer tools

`aitools` drives GitLab issues, merge requests and pipelines with an agent behind them. The
autopilot subcommands — `implement` and `milestone-implement` — are non-interactive from end to
end. The rest prompt before they post, push or approve; `--auto`, or a stdin that is not a
terminal, takes the default for every one of those prompts.

```text
aitools implement <issue>                    # one issue, open to merged merge request
aitools milestone-implement <milestone>      # the same for a whole milestone, --parallel N at once
aitools mr-review [<MR>] [--fix]             # multi-agent review, finding by finding
aitools mr-watch [<MR>]                      # watch the pipeline, fix what fails
aitools mr-fix [<MR>]                        # address unresolved review threads
aitools mr-create, mr-describe, mr-update    # open or reword a merge request
aitools job-diagnose <job-id>                # diagnose one CI job failure
aitools issue-update <issue>                 # rewrite an issue description
aitools release                              # cut a release with generated notes
aitools pipeline-retry <pipeline>
aitools tell <issue> "..."                   # instruct a running strand
aitools completions                          # shell completions
```

`mr-review` prints each finding with its context and asks whether to post it; `--auto` posts them
all, and `--fix` sends them to an agent that commits the fixes instead of posting anything.

`aitools --help` and `aitools <subcommand> --help` list the flags. Tests live in
`cicd/aitools/tests/` and run with `aitools-test`, always from `cicd/` — inside `cicd/aitools/`
the `aitools.py` module shadows the `aitools` package and every import fails.

## Where a subcommand runs

**Every subcommand that touches a branch works in a checkout dedicated to it**, added under a
directory derived from the primary checkout's own — `<checkout>-worktrees/<branch>`, so a primary
checkout at `~/workspace/loom` gets `~/workspace/loom-worktrees/<branch>` — and reused on later
runs, so no subcommand moves the invoking tree's branch and two runs can share a machine.
`LOOM_WORKTREES_ROOT` overrides the directory. A branch already checked out in the invoking tree
is used in place, since git refuses to check one out twice. The exception is `mr-create`, whose
input is the uncommitted work already sitting in the invoking tree.

**The one thing that removes a worktree is `implement`, and only once its MR has been merged** —
every other ending leaves work the branch's checkout is the place to pick up from. It refuses
rather than forces: the invoking checkout, a path git does not list as a worktree of the
repository, and anything `git worktree remove` declines, which includes a dirty or locked tree.
`--force` is never passed, so uncommitted work is reported and kept. The branch itself is left
alone; `cicd/git_cleanup_worktrees.py` prunes the rest.

**The agent always runs inside that worktree's own devenv environment** (`direnv exec`), and a run
fails rather than falling back when the environment cannot be entered. Without it `python`,
`pytest`, `black` and `aitools` itself resolve to the *primary checkout's* sources, so the agent
tests code that is not the code it just wrote, and a worktree that has never been entered has no
`core.hooksPath`, so `git commit` skips the whole pre-commit set. Set `AITOOLS_SKIP_DEVENV=1` only
where the environment is baked in and there is no direnv.

**That environment also decides which Claude Code account the agent uses.** A repository where
`setup-ai-home --claude` has been run sets `CLAUDE_CONFIG_DIR` in every checkout of it, so the
agent signs in as that repository's account; one where it has not uses the machine's, as any other
session does.

A home set up with no login in it is the state worth recognising, because every subcommand with an
agent behind it then fails within seconds of starting one. `mr-review` says as much — it reports
that the review agent did not complete, and logs the backend's exit code and the path to its
transcript. `implement` and `milestone-implement` do not: their review passes print a finding
count, and a pass whose agent never ran prints a zero that reads exactly like a clean one.
`claude auth login` in the checkout is the whole of the fix.

The backend runs headlessly, bounded by silence on its output stream (`AI_AGENT_IDLE_TIMEOUT`,
600s) rather than by wall clock (`AI_AGENT_TIMEOUT`, 7200s, a backstop), with a JSONL transcript
per run under `$XDG_STATE_HOME/loom/aitools/<branch>/`. Nothing prunes those. Whether an agent did
any work is read from git, never from its exit code.

## `implement`: one issue to a merged merge request

`aitools implement <issue>` takes one GitLab issue from open to a **merged merge request** with no
user interaction anywhere: it finds or creates the branch and merge request, runs the
implementation agent, pushes, takes the MR out of Draft, starts exactly one pipeline for the head
commit, runs one AI review pass that posts its findings as inline comments, fixes them, replies to
each thread saying what changed and resolves it, then polls until CI passes, fixing failures as
they come.

Flags: `--max-fix-rounds N` (default 5), `--timeout-minutes N` (default 240), `--no-review`,
`--no-resume`. The caps are the only brakes on a loop that pushes to branches and can close and
reopen merge requests unattended.

### Waiting for a pipeline is the run's job and never an agent's

An agent may retry one — `aitools pipeline-retry` is in the CI-fix prompt for a transient failure —
but every prompt that pushes forbids polling a status, sleeping until a pipeline finishes or
watching a job. An agent asleep beside a pipeline is a turn, a context and a quota spent on
something the run is already watching.

### Order of work on every poll

Putting the MR in order comes first: a branch that cannot merge, or that has review threads nobody
has answered, is made no readier by another pipeline — or by another review heaped on top of the
findings already standing.

**A merge left open by a stopped run is concluded before the checkout is read for anything else.**
git refuses every later merge with "You have not concluded your merge", which reads as the branch
being unmergeable, and the half-merged files make the checkout dirty, which reads as the
implementation agent having left work behind — so a branch in that state would be sent back to the
agent for ever and its merge never finished.

**A conflicted branch is settled before its pipeline is even read.** It is behind its target, which
is as often as not why CI is failing, so waiting for green first would wait forever.

### Keeping the branch current

**Every push a run makes takes what origin carries for the branch first**, through one helper all
of them go through. CI commits to the branch on every pipeline — the jobs that regenerate
`THIRD-PARTY.md`, the SBOMs and the frontend API types push a `chore(ci)` commit — so a push that
has not integrated origin is refused as a non-fast-forward.

**Anything about to change the code brings the branch up to its own remote and then to its
target** — implementing an issue, fixing a failed pipeline, answering a review thread — so what the
agent writes is written against the tree the branch will land in, and the pipeline that follows
builds that rather than something older. A branch already carrying its target costs one fetch.

**A run that is only watching does not merge**: a branch nobody is about to touch gains nothing
from a merge commit, and the pipeline it would start builds the same code twice. The one exception
is a branch that cannot merge at all, which is repaired whenever it is seen, because nothing else
about it can make progress until it is.

### The review pass

**The review pass runs only for a merge request that has never been reviewed**, asked of the MR's
own threads and of nothing else. A branch can reach green having been reviewed by nobody, so
treating green as reviewed leaves such an MR unable to be reviewed and — since the approval wants
the same evidence — unable ever to be approved. It runs before the merge wait for the same reason.
In practice it means one this run just opened: an MR already carrying review threads has had its
pass, resolved or not, and a second one adds fresh findings beside the old. An MR whose threads
cannot be read counts as reviewed: skipping a pass costs a review, running a redundant one costs a
merge request nobody can read.

The reply and the resolve happen **only when the fix agent actually committed something**, and a
thread whose reply cannot be written is left open — an unexplained resolution is worse than an
unanswered finding. Resolving is confined to threads this tool opened itself; a reviewer's thread
is theirs to close.

### The merge wait

**A green pipeline is a checkpoint, not the end.** The run then waits for a human to merge, and
while it waits it keeps the MR ready, in two ways.

**It merges an up-to-date `origin/<target>` back in**, resolving conflicts with an agent, whenever
GitLab reports the MR unmergeable in a way that fixes — `has_conflicts`, a `detailed_merge_status`
of `conflict` or `broken_status`, or, where that field is absent, a `merge_status` of
`cannot_be_merged`. Nothing else, since a missing approval or an open thread is somebody else's to
clear. `has_conflicts` is asked **first and on its own**: `detailed_merge_status` names a single
blocker in GitLab's order of precedence, so an MR that both conflicts and has an open thread
reports `discussions_not_resolved` and says nothing about the conflict — and since a review pass
leaves threads of its own, reading that field alone leaves such a branch conflicted indefinitely.

**It addresses every unresolved review thread whose last note is somebody else's**, together with
the findings it posted itself and never came back to. **Every open thread goes to the agent to be
fixed**, ours included, before any of them is answered: a review pass posts its findings before it
fixes them, so a run stopped between the two leaves findings nobody acted on, and a thread answered
while the code still says what the finding complained about is an answer that is not true.

Every thread is then **replied to**, ours and a reviewer's alike, because having replied is what
marks a thread dealt with — a thread the run never answers is picked up again on the next poll and
handed to a fresh agent for the life of the MR. Only our own are **resolved**; a reviewer's stays
open until they are satisfied, and a reviewer answering back puts the thread up again, which is why
nothing re-fixes one in a loop. Ours are answered and closed **only when the fix agent committed
something**, and a reviewer's thread that produced no change is told exactly that rather than being
handed a model-written account of a change that was never made. When the token has no user to
compare against (a CI job token), no thread is touched at all. Each of those pushes, so the branch
goes back through CI before the wait resumes.

`AutopilotLimits.max_merge_rounds` bounds this stretch, and it bounds the *work*, not the waiting:
past it the MR is still watched for being merged, it just stops being rewritten to keep it ready.
It counts every poll that acted on the MR, not only the ones that reached a commit — an agent run
costs a turn and a context whether or not anything came of it, so a reviewer asking something
nobody can act on would otherwise be met with a fresh agent every poll for as long as the MR
stayed open.

### Approval

**It approves an MR for exactly as long as the MR itself meets every criterion**, asked of the
merge request rather than inferred from what a poll happened to do: a review pass has run on it —
asked of the MR's own threads, not of the run's review counter, which is also set when a run
resumes onto a branch an earlier one took green — no discussion is open, **its pipeline passed on
the commit the MR is on**, the description says something about the branch, it merges into its
target, its title is a conventional commit subject, and its checkout holds no open merge, no
uncommitted work and nothing unpushed with the MR on the branch's head commit. "Nothing was pushed
this poll" is not the same thing: a fix agent that changed nothing, a thread answered without a
code change and a failed API read all push nothing.

The approval is withdrawn, naming what is missing, as soon as any of it stops holding, since one
left on a branch that has moved says a pipeline passed on code nobody built. **The approval is the
signal to read when deciding what to merge.** It needs `merge_requests_author_approval` enabled on
the project: every MR a run opens is authored by the user it runs as, and a project that forbids
self-approval refuses this with a 401, which is reported once and remembered against the project
rather than retried every poll.

**It never merges.**

### When a run ends

**The clock bounds the work and never the waiting.** A run whose merge request is still open keeps
waiting however long that takes, because the moment it needs attending is the one after it would
have stopped — the target moves, the branch stops merging, and nobody is there to merge it back.
`--timeout-minutes` bounds a stretch of work, and a push that sends the run back to work starts
that budget again.

The run ends when the MR is merged (`merged`), when somebody closes it (`mr_closed`), or when a
stretch of work runs out of clock (`timed_out`). **On `merged`, and only then, the branch's
worktree is removed.** `merged` is the only outcome that exits zero, which is what
`milestone-implement` reads back.

### Metadata the run keeps current

**The MR's title and description are rewritten from the branch whenever it gains a commit** — the
implementation, a review fix, a CI fix, a merge of the target — so what the MR says is what the MR
contains. Keyed on the head commit, so a branch nobody is touching is never reworded under its
reviewers, and a run resuming onto a branch an earlier one described leaves it alone.

**The issue and its MR are both assigned to the user the run speaks as**, added to whoever is
already assigned rather than replacing them. The issue matters for its own sake: `--assigned-to`
reads exactly that, so an issue nothing assigns is invisible to it.

**The MR is put in its issue's milestone**, checked on every run rather than only at creation,
since an MR opened through the API inherits nothing from the issue it closes and a milestone board
would otherwise show the issues being worked and none of the merge requests doing the work. GitLab
takes `milestone_id` as the project-wide id, not the iid its URL and board are numbered by.

### Resuming

**A rerun starts at the first step the branch and its MR have not already got past**, so an
interrupted run is carried on rather than begun again. The step is read back off git and GitLab
each time rather than recorded as the run goes along, because a file saying where a run stopped
describes a run that a crash, a `git reset` or a hand-edited branch has since made a fiction:

| State of the branch | Where the rerun starts |
| --- | --- |
| dirty checkout, or no commits of its own | the implementation agent |
| committed work origin does not have | the push |
| pushed, nothing running its head | the pipeline |
| passed pipeline on an undrafted MR | done — returns green without running anything |

"Commits of its own" is counted against `origin/<target>` **after fetching it**, because that ref
is only as fresh as the last thing to fetch it in the checkout every run shares. A branch GitLab
has just cut from the target's real tip otherwise appears to carry every commit the target has
gained since, so work nobody has written reads as committed and pushed and the rerun starts at the
pipeline on an empty branch.

What the branch adds to its target is then asked once more before anything is published, since
that is the condition the rest of the run needs: a branch identical to its target ends the run as
`no_commits` rather than having its MR undrafted and a pipeline asked for. GitLab refuses a
pipeline for an empty diff with a 405 that says nothing about why, and the MR is by then open,
non-draft and carrying nothing for a reviewer. The same 405 answers an MR that has lost track of
its branch head, which closing and reopening the MR does clear — so that remedy is applied only
when the MR has actually lost its head commit or reports `preparing`, never to a refusal a reopen
cannot change.

Every other step is idempotent: the open MR is found rather than created, the worktree reused, a
pipeline for the head adopted rather than duplicated. The implementation agent is the one that is
not — handed an issue whose work is already committed it finds nothing to do, and the run ends as
`no_commits` with a finished branch sitting untouched. `--no-resume` runs the agent whatever state
the branch is in.

## `milestone-implement`: a whole milestone

`aitools milestone-implement <milestone> [--parallel N]` does the same for every open issue in a
milestone, `N` at a time (default 1), each strand in its own **tmux window** on a private socket,
with per-strand logs under `$XDG_STATE_HOME/loom/aitools-logs/`. The parent prints the attach
command, blocks until every strand finishes and exits non-zero if any did not finish.

**The session does not outlive the parent**: `Ctrl-C`, `SIGTERM` and `SIGHUP` all take the strands
down with it, because a strand that commits, pushes and comments as itself is a loose end rather
than a background job once nothing is watching it, and it holds the milestone's session against the
next run. Stopping one costs the agent's working time and nothing else: what it committed is on the
branch, what it did not is in its worktree, and the next run reads both and carries on. Only
`SIGKILL` can strand a session, and the next run clears that.

**A strand lives until its MR is merged**, so a milestone run is long-lived by design and
`--parallel` is how many MRs are kept ready at once, not how many are built at once. tmux is
required; `--no-tmux` runs the issues in-process one after another instead.

**The work list is taken once unless `--poll-interval MINUTES` is given**, which re-reads the
milestone on that interval and starts a strand for anything that has joined it — triage into a
milestone being worked goes on for as long as the run does, and without it every issue arriving
after the first read is invisible until somebody restarts the command. A poll skips every issue the
run has already queued, started or **finished with**, keyed on issue iid: `merged` is the only
outcome that ends a strand successfully, and `mr_closed`, `no_commits` and `timed_out` all leave
the issue open and in the milestone, so an issue this run is done with would otherwise be
relaunched every interval for the life of the run. A poll also de-duplicates its own answer —
GitLab pages the issue list by offset and hands the same record back twice when the list shifts
between pages, and two copies mean two agents committing to one branch. The milestone is
**re-resolved by iid on every poll**, because the issues API matches a milestone by *title*:
renaming one mid-run, an ordinary thing to do to a milestone being triaged, otherwise answers every
later poll with an empty list that is indistinguishable from "nothing new". `--assigned-to` applies
to each re-read, which is how a split milestone picks up what is assigned to somebody after the
fact. A failed read — a 5xx, a rate limit, a dropped connection — costs that interval and nothing
else; ending the run over it would cost every strand still going, and a run of them is reported, so
a watch that can never succeed again is distinguishable from a quiet milestone.

It is opt-in because it changes what the command *is*: a watching run has no drained state to end
on, so it runs until it is stopped and its exit code stops meaning "the milestone is done".
Stopping one prints the same per-issue summary a drained run prints and exits non-zero if any
strand had not finished, which for a watching run is the usual case. Starting one on a milestone
with nothing open yet is therefore allowed, where without the flag that prints "No open issues" and
returns. `--no-tmux` does not poll and refuses the flag rather than ignoring it. The interval is a
positive number of minutes, `0` included in what is refused.

**An issue's state is read again at the moment its strand starts, not only when the list was
taken.** An issue waits behind `--parallel` for as long as the milestone takes, and its own merge
request can merge and close it in that time; a strand started for it then finds no *open* merge
request, opens a second one, recreates the branch GitLab deleted on merge, and sets a review pass
on work that is already on the target. One that has closed while it waited is dropped from the
queue and reported as such. An issue that cannot be read is taken as open — the run's own queue is
better evidence than a request that did not land.

`--assigned-to USERNAME` narrows the run to the milestone's issues that user is an assignee of,
which is how two people split a milestone without each other's issues. An issue with several
assignees matches on any of them, and a leading `@` and any casing are accepted. The match is made
here rather than by GitLab's `assignee_username` query parameter — that one is an array, and a
scalar sent where an array is expected is ignored rather than refused, which would hand this
command every issue in the milestone to implement unattended. A username nobody is assigned
therefore runs nothing and says so.

It takes the same caps and the same `--no-resume` as `implement`, and each strand resumes its own
issue, so rerunning the milestone picks up every issue where it stopped and goes straight to the
merge wait for the ones already green — without re-reviewing them or rewriting their descriptions.
A rerun clears a session a `SIGKILL` left behind by itself, and only refuses while strands are
actually still running, naming them; what those windows held is already in the strand logs. A
session that goes away under a running parent — killed by hand, or a tmux server that died — ends
the run rather than leaving it polling a session that is not there, and the strands it was watching
are reported as unknown. To end live strands by hand:

```bash
tmux -S "$XDG_RUNTIME_DIR/aitools-milestone-<iid>.sock" kill-server
```

### Instructing a running strand

`aitools tell <issue> "..."` hands instructions to the **next** agent that run starts, under an
`## Instructions from the operator` heading telling the agent it outranks the task description. Not
the agent already going: one is a subprocess handed its whole prompt when it began. Every agent a
run starts picks them up, not only the implementation one, because they are attached where the
backend is invoked.

They travel through a file per branch under `$XDG_STATE_HOME/loom/aitools/<branch>/`, **not**
through the pane's stdin: a tmux pane is a terminal shared with every child a run starts —
`direnv`, `git`, the backend — and a second reader on it is a race over who gets a keystroke, which
leaves a strand blocked on a read nobody knew it had made until somebody presses enter.

## The prompts

`cicd/aitools/prompts.py` holds every agent prompt. `RUNNING_TESTS` is the shared block telling an
agent to scope its test runs to what it changed, that the pre-commit hooks run on commit so `prek`
needs no running by hand, and that `run-integrationtest` and the appliance VM builds are CI's to
run and not an agent's — see `integrationtest/README.md` for what the integration tests do to the
machine's one cluster.
