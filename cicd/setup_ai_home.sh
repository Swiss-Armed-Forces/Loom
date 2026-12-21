#!/usr/bin/env bash
#
# Gives an AI assistant an account of its own for this repository, by creating
# the directory devenv.nix points that tool at.
#
# Why that is worth doing, what the marker file is for and what it costs are in
# the `setup-ai-home` section of cicd/README.md.
#
set -euo pipefail

# Every assistant this knows how to set up. The flags, the report and the
# directories are all driven from here; the login below is the only part that
# is per-tool.
readonly TOOLS=("claude" "opencode")

# Written into a tool's directory, and what devenv.nix probes. An empty file
# whose content never changes keeps the directory itself out of devenv's
# evaluation cache -- an assistant rewrites its own directory as it runs, and
# devenv hashes the contents of a directory it reads, so probing the directory
# would re-evaluate devenv.nix every time the assistant touched it.
readonly MARKER=".devenv-opt-in"

usage() {
    cat <<'EOF'
Usage: setup-ai-home --ai-home DIR [--claude] [--opencode]

Creates this repository's home for the named assistants and, where the tool
signs in rather than reading an API key from the environment, starts that
login. Naming none of them reports what is set up already.

  --ai-home DIR
      Where the homes live, one subdirectory per tool. Supplied by the devenv
      wrapper.
  --claude
      Claude Code: the whole configuration directory, credentials and sessions
      included (CLAUDE_CONFIG_DIR).
  --opencode
      OpenCode: its configuration directory and session database
      (OPENCODE_CONFIG_DIR, OPENCODE_DB). This repository authenticates
      OpenCode from the environment rather than from a stored credential, so
      this isolates state rather than binding an account.
EOF
}

is_tool() {
    local candidate="${1}" tool

    for tool in "${TOOLS[@]}"; do
        if [[ "${tool}" == "${candidate}" ]]; then
            return 0
        fi
    done

    return 1
}

contains() {
    local needle="${1}" item
    shift

    for item in "${@}"; do
        if [[ "${item}" == "${needle}" ]]; then
            return 0
        fi
    done

    return 1
}

# The umask rather than a chmod afterwards: the directory is never group- or
# world-readable, not even between the two commands. A directory that is
# already there keeps the mode its owner gave it.
create_home() {
    local dir="${1}"

    (
        umask 077
        mkdir -p -- "${dir}"
    )

    if [[ ! -e "${dir}/${MARKER}" ]]; then
        : > "${dir}/${MARKER}"
    fi
}

report() {
    local ai_home="${1}" tool dir
    local found=0

    for tool in "${TOOLS[@]}"; do
        dir="${ai_home}/${tool}"
        if [[ -e "${dir}/${MARKER}" ]]; then
            echo "[*] ${tool}: ${dir}"
            found=1
        fi
    done

    if [[ "${found}" -eq 0 ]]; then
        echo "[*] No assistant has a home in this repository; every one of them"
        echo "    uses the home it shares with the rest of the machine."
        echo "[*] Run 'setup-ai-home --help' for the options."
    fi
}

main() {
    local ai_home="" tool
    local failed=0
    local wanted=()

    while [[ ${#} -gt 0 ]]; do
        case "${1}" in
            --ai-home)
                shift
                if [[ ${#} -eq 0 ]] || [[ "${1}" == -* ]]; then
                    echo >&2 "[!] Error: --ai-home needs a directory"
                    usage >&2
                    return 1
                fi
                ai_home="${1}"
                shift
                ;;
            -h | --help)
                usage
                return 0
                ;;
            --*)
                tool="${1#--}"
                if ! is_tool "${tool}"; then
                    echo >&2 "[!] Error: unknown argument '${1}'"
                    usage >&2
                    return 1
                fi
                wanted+=("${tool}")
                shift
                ;;
            *)
                echo >&2 "[!] Error: unknown argument '${1}'"
                usage >&2
                return 1
                ;;
        esac
    done

    if [[ -z "${ai_home}" ]]; then
        echo >&2 "[!] Error: --ai-home is required"
        usage >&2
        return 1
    fi

    if [[ "${#wanted[@]}" -eq 0 ]]; then
        report "${ai_home}"
        return 0
    fi

    create_home "${ai_home}"

    for tool in "${wanted[@]}"; do
        create_home "${ai_home}/${tool}"
        echo "[*] ${tool}: ${ai_home}/${tool}"
    done

    # Claude Code is the one that signs in. The flow opens a browser and cannot
    # be done on anyone's behalf: which account a repository uses is the
    # decision the directory records.
    #
    # A login that does not complete leaves the directory there and no
    # credential in it, which is the state every agent-backed `aitools`
    # subcommand fails in, so it is reported rather than left to be discovered.
    # The directory is created either way, so the reload below is needed either
    # way too.
    if contains "claude" "${wanted[@]}"; then
        if ! CLAUDE_CONFIG_DIR="${ai_home}/claude" claude auth login; then
            echo >&2 "[!] The login did not complete. ${ai_home}/claude is set up"
            echo >&2 "    and holds no account, which is the state an agent exits"
            echo >&2 "    in. Re-run 'setup-ai-home --claude', or remove the"
            echo >&2 "    directory to opt back out."
            failed=1
        fi
    fi

    echo "[*] Run 'direnv reload' in every checkout and worktree already loaded"
    echo "    for this to take effect -- each has an environment of its own --"
    echo "    and again after removing a home, which the cached one goes on"
    echo "    pointing at."

    return "${failed}"
}

main "${@}"
