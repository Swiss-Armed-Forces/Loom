# shellcheck shell=bash
#
# Uploads the git-lfs objects the ref being pushed needs.
#
# git-lfs does this from a pre-push hook of its own, and there is no room for
# one here: prek owns core.hooksPath and writes a single pre-push hook, so
# `git lfs install` runs with --skip-repo (devenv.nix). Without something in its
# place a branch that adds a file matched by any .gitattributes `filter=lfs`
# rule pushes pointers whose objects never leave the machine, and the server
# declines the whole ref with "LFS objects are missing".
#
# `git lfs push <remote> <ref>` asks the remote which objects it is missing and
# sends only those, so this needs neither the ref list git feeds a real pre-push
# hook on stdin -- prek reads that itself to work out the file list -- nor a
# diff of its own. A push with nothing to upload costs one request.
#
# A failure here fails the push, which is the point: the server would decline it
# a moment later with a message that names no file.
#
# Unlike the rest of cicd/, this has no shebang and no executable bit: it is
# inlined into a derivation by devenv.nix rather than run from the checkout,
# because a hook that fires on every push has to exist on every branch.
#
# `set -euo pipefail` is applied by writeShellApplication; it is restated here
# so shellcheck reads the program that actually runs.
set -euo pipefail

main() {
    local remote branch

    # prek sets both for a pre-push hook. The fallbacks are for running this by
    # hand, where the current branch and the only remote are what is meant.
    remote="${PRE_COMMIT_REMOTE_NAME:-origin}"
    branch="${PRE_COMMIT_LOCAL_BRANCH:-}"
    if [[ -z "${branch}" ]]; then
        branch="$(git rev-parse --abbrev-ref HEAD)"
    fi

    # A detached checkout has no branch name: the fallback above prints "HEAD",
    # which names no ref `git lfs push` can resolve. Nothing is uploaded and the
    # push is let through.
    if [[ "${branch}" == "HEAD" ]]; then
        return 0
    fi

    git lfs push "${remote}" "${branch}"
}

main "$@"
