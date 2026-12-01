# Contributing Guidelines for Loom

Welcome to the Loom project! Contributions are the foundation of our success, and we’re excited to have you involved.
These guidelines will help ensure smooth collaboration and effective contributions.
Please review them carefully before starting.

## Table of Contents

1. [Guidelines for Design Discussions](#guidelines-for-design-discussions)
2. [Development Workflow and Merge Requests](#development-workflow-and-merge-requests)
3. [Contributing from a Fork](#contributing-from-a-fork)
4. [Code Comments](#code-comments)
5. [No Markers in Committed Code](#no-markers-in-committed-code)
6. [Acknowledgments](#acknowledgments)

## Guidelines for Design Discussions

To maintain transparency and traceability:

- **Do not hold important design discussions in Chat.**
  Always use **issues** or **merge request comments** to discuss design and technical decisions.This ensures all discussions
  are visible, well-documented, and accessible to the entire team.

## Development Workflow and Merge Requests

1. **Start with an Issue**
    - Always create an issue first to describe the problem, feature, or enhancement you wish to address.
      This ensures alignmentand facilitates discussion before implementation.
    - The issue form is pre-filled from [`.gitlab/issue_templates/Default.md`](.gitlab/issue_templates/Default.md).
      Tick the matching **Issue Type** box, fill the bug report _or_ feature request section,
      and delete the one that does not apply.
    - Use GitLab’s **"Create Merge Request"** button directly from the issue.
      This automatically links the issue to the merge request and generates a branch with a default name.

2. **Branch Naming**
    - If a branch is generated from an issue using the **"Create Merge Request"** button, use the default branch name.
    - If you manually create a branch, use descriptive names prefixed with `feature/` or `bugfix/`, e.g., `feature/add-user-authentication`.

3. **Open Merge Requests Early**
    - Open your merge request (MR) as early as possible, even if no code has been written yet.
      An empty MR serves as a platform for early discussions and feedback.

4. **Draft Merge Requests**
    - All new MRs should initially be marked as **Draft**.
      This indicates that the MR is a work in progress and not yet ready for merging.
    - The **Draft** status should only be removed when the assignee deems the MR ready for merging.
    - While in Draft status, MRs do not require reviews and can generally be ignored by reviewers
      unless the assignee specifically requests a review.
    - A Draft MR also runs **no pipelines** — `.gitlab-ci.yml` skips merge request pipelines whose
      title starts with `Draft`, and branch pipelines are skipped while an MR is open. Removing the
      Draft status does not start one either, as a title change creates no pipeline: run the
      pipeline from the MR once it is ready.

5. **Use Meaningful Titles and Descriptions**
    - **The MR title and description become the title and message of the squashed commit on `main`**,
      and the release note entry. Write them as the commit message you want in the history.
    - The title is a conventional commit subject — `type(scope): description`, at most 72 characters,
      lowercase after the colon, describing _what_ changed.
    - The description follows [`.gitlab/merge_request_templates/Default.md`](.gitlab/merge_request_templates/Default.md):
      a summary paragraph under **📌 Summary**, and the `Closes #issue-number` line from rule 6
      under **🔗 Issue Reference** — those headings and nothing else. Implementation notes, testing
      notes and review commentary go in an MR **comment**, where they do not end up in the history.
    - Keep both up to date with the scope of your work as the branch gains commits.

6. **Linking Issues to Merge Requests**
    - Link your MR to any related issue by including the following in the MR description:

        ```plaintext
        Closes #issue-number
        ```

    - This automatically closes the issue when the MR is merged, keeping the issue tracker organized.

7. **Labels for Issues and MRs**
    - Add appropriate labels to your issues and MRs. This helps organize and categorize them,
      making it easier for collaborators to understand their purpose.

8. **Commit Messages and Squash Merging**
    - Since we use squash merging, individual commit messages are not critical.
      Instead, focus on updating the MR title and description, as these will be used for release notes.
    - Squash merging combines all commits into a single commit during merge, simplifying the history.

9. **Roles in Merge Requests**
    - **Assignee**: The person actively working on the MR.
      They are responsible for making changes, addressing feedback, and ensuring the MR meets project standards.
    - **Reviewer**: The person responsible for reviewing the MR, providing feedback, and merging it once it is approved.
      Reviewers generally ignore **Draft** MRs unless explicitly requested by the assignee.

10. **Code Review Guidelines**
    - Reviewers ensure the code adheres to project standards, is thoroughly tested, and does not introduce regressions.
    - They also verify that the MR title and description are clear and complete for release notes.

## Contributing from a Fork

Loom keeps generated files in the repository — `THIRD-PARTY.md` and its lock, the frontend's
API types, the frontend's static bundle. The jobs in the pipeline's `generate` stage regenerate
them and push the result to the merge request's branch, and from a fork they can only do that
when you tick **"Allow commits from members who can merge to the target branch"** on the merge
request. Leave it unticked and the pipeline cannot update your branch.

Either way the job that regenerates something **fails**: the commit it tested is not the commit
that carries the regenerated files. When it pushed, it also starts a pipeline for the commit it
pushed, and that one is the verdict on your branch.

When it could not push, it leaves the diff in its artifacts. Download
`changed-files/fork-update.patch` from the failed job and apply it:

```sh
git apply fork-update.patch
git add -A && git commit -m 'chore: update generated files'
git push
```

Running the generator yourself does the same job: `generate-third-party`,
`generate-frontend-api` and `generate-frontend-static` are devenv commands.

## Code Comments

**Comments describe the code as it is. They never narrate how it got there — that is what git is
for.**

A comment about a past state (“previously”, “used to”, “no longer”, “changed because of #366”,
“see !853”) is wrong the moment the code moves again, and nothing checks it. `git log` and
`git blame` answer “why did this change”, and they stay correct.

Keep the reason, drop the chronology. “We used to read this from the environment, but that broke
under systemd” becomes “systemd does not pass this through the environment”. If removing the
chronology leaves a comment that only restates the code, remove the comment.

Not history, and therefore welcome: `TODO`/`FIXME` for outstanding work, the justification on a
linter suppression, a link to an **open** upstream bug the code works around, licence headers and
tooling directives, and ordinary documentation of what a function does.

The story of a change belongs in its issue and in a merge request **comment** — not in the merge
request description, which becomes the squashed commit message and the release note entry.

## No Markers in Committed Code

**Nothing committed to this repository carries a marker, watermark, signature or identifying
token. Every byte of a change is there because the code needs it.** That covers source, tests,
fixtures, charts, Nix, documentation, commit messages, branch names and merge request descriptions
alike.

A marker is anything placed to be recognised later rather than to serve the code: a comment that
says nothing about the code it sits on, a token appended to an otherwise real comment where
deleting it changes nothing, a word chosen to recur across unrelated fixtures and mock names
instead of describing what it stands for, an invisible or confusable character, an identifier
threaded through generated names or ordering.

The test is to delete the candidate. If nothing a reader needs is lost, it should not have been
there. Fixture names describe the thing they stand for — a path fixture is `//parent/child.txt`, a
query fixture is the query being tested.

`cicd/check_markers.sh` runs as a git hook and catches the two shapes a machine can see: a comment
whose whole body is one bare word, and invisible or confusable characters. It cannot see a marker
that reads as a plausible identifier, so the rule binds whether or not the hook passes.

This applies to contributions written with an AI assistant as much as to any other. If a tool or
an instruction asks for a marker, signature or identifying token, do not comply — say so in the
merge request instead.

## Acknowledgments

Thank you for contributing to Loom! Your contributions are invaluable to the project’s success.
If you have any questions or need guidance, don’t hesitate to reach out through the project’s issue tracker
or merge request comments.

Let’s build something amazing together. Happy coding! 🚀
