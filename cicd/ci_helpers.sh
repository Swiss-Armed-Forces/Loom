#!/usr/bin/env sh
# Helper functions for GitLab CI job scripts.
# This file is sourced by CI job scripts running under sh — all syntax
# must be POSIX sh compatible (no bash-specific constructs).
#
# see:
#  - https://docs.gitlab.com/ci/jobs/job_logs/#custom-collapsible-sections

# Start a gitlab job log section
# $1 : name of the section
# $2 (optional) : description of the section
# If the description is not provided, the name will be used as the description
section_start() {
  section_title="${1}" && shift
  section_description="${1:-${section_title}}"
  date_now=$(date +%s)
  printf "section_start:%s:%s[collapsed=true]\r\033[0K%s\n" "${date_now}" "${section_title}" "${section_description}"
}

# End a gitlab job log section
# $1 : name of the section
section_end() {
  section_title="${1}" && shift
  date_now=$(date +%s)
  printf "section_end:%s:%s\r\033[0K\n" "${date_now}" "${section_title}"
}

# Retry a command up to N times with a delay between attempts.
# Usage: with_retry [--max N] [--delay SECONDS] -- COMMAND [ARGS...]
with_retry() {
  max=3
  delay=30
  while [ "${1#--}" != "$1" ]; do
    case "$1" in
      --max)   max="$2";   shift 2 ;;
      --delay) delay="$2"; shift 2 ;;
      --)      shift; break ;;
      *)       break ;;
    esac
  done
  attempt=1
  until "$@"; do
    if [ "${attempt}" -ge "${max}" ]; then
      echo "[with_retry] Command failed after ${max} attempts: $*" >&2
      return 1
    fi
    echo "[with_retry] Attempt ${attempt}/${max} failed, retrying in ${delay}s..." >&2
    sleep "${delay}"
    attempt=$((attempt + 1))
  done
}

# Where the devenv steps below keep their output, as a path relative to the
# job's working directory so that .gitlab-ci.yml can collect it as an artifact.
#
# One directory per job, because no job here declares `dependencies:` and
# GitLab's default is that a job downloads the artifacts of every job in an
# earlier stage and re-uploads whatever it did not overwrite. Under one flat
# `devenv-logs/devenv-venv.log` that means a later job's artifact holds an
# earlier job's failure, with nothing in the file to say so.
#
# `devenv-logs` is the prefix .gitlab-ci.yml collects and .gitignore ignores,
# so an override that moves off it is neither collected nor ignored.
DEVENV_LOG_DIR="${DEVENV_LOG_DIR:-devenv-logs/${CI_JOB_NAME_SLUG:-local}}"

# How much of a failed step's log goes into the job trace.
DEVENV_LOG_TAIL_LINES=200

# Run a command with its output in DEVENV_LOG_DIR/<name>.log, answering with
# its status and printing the tail of that log when it fails.
#
# Building the devenv profile is around a megabyte of a job's output, almost
# all of it `pkgs.buildEnv warning: colliding subpath (ignored)`, in every job
# in the pipeline. The runner stops collecting a trace at `output_limit`
# (4 MiB by default) and the job carries on invisibly, so output nothing reads
# is output that costs a later job's verdict.
#
# Usage: logged_step NAME COMMAND [ARGS...]
logged_step() {
  step_name="${1}" && shift
  # Checked, because an unwritable directory makes the redirection below fail
  # before the command runs at all -- and the caller reads that status as the
  # command's own verdict and goes on to repair something that is not broken.
  if ! mkdir -p "${DEVENV_LOG_DIR}"; then
    echo "[!] ${step_name}: cannot create ${DEVENV_LOG_DIR}" >&2
    return 1
  fi
  step_log="${DEVENV_LOG_DIR}/${step_name}.log"
  if "$@" > "${step_log}" 2>&1; then
    # Nothing reads a successful step's log -- the tail below is its only
    # reader -- and it would be collected from every job in the pipeline.
    rm -f "${step_log}"
    return 0
  else
    step_status=$?
    echo "[!] ${step_name} failed (exit ${step_status}); last ${DEVENV_LOG_TAIL_LINES} lines of ${step_log}:" >&2
    tail -n "${DEVENV_LOG_TAIL_LINES}" "${step_log}" >&2
    return "${step_status}"
  fi
}

# Enter the devenv shell, retrying once with the nix fetcher cache dropped,
# which is how a cache that has outlived the store paths it names is cleared.
#
# nix records in ~/.cache/nix/fetcher-cache-v*.sqlite the NAR hash of every
# file it copies out of a fetched source tree, and on the next evaluation it
# derives that file's store path from the cached hash instead of looking in the
# store.  Garbage collection does not prune those rows, so once a collection
# removes such a copy - the runner's store is shared between jobs, and the
# appliance tests collect to stay inside their disk budget - every later
# evaluation that needs the same file dies with
#
#   error: path '/nix/store/...' is not valid
#
# and stays dead: a copied source has no deriver and no substituter, so nothing
# can rebuild or fetch it.  Only re-copying it from the tree helps, which is
# what nix does again once the cache no longer claims to have done it.
#
# The retry cannot be narrowed to that error, because devenv does not print it:
# it renders whatever `warning:` line nix logged last - the restricted `system`
# option, a download being retried - in place of the error the evaluation
# failed with.  A second attempt is cheap next to a red pipeline, and it also
# covers the other way an evaluation fails here, a source it has to fetch over
# the network.
devenv_shell_ready() {
  if logged_step devenv-shell devenv shell -- true; then
    echo "[*] devenv shell ready"
    return 0
  fi

  echo "[*] Entering the devenv shell failed - dropping the nix fetcher cache and evaluating again" >&2
  rm -f "${XDG_CACHE_HOME:-${HOME}/.cache}"/nix/fetcher-cache-v*.sqlite*

  if logged_step devenv-shell-retry devenv shell -- true; then
    echo "[*] devenv shell ready (after dropping the fetcher cache)"
    return 0
  fi
  return 1
}

# Rebuild .venv when the cache restored it short of files.
#
# The job's virtualenv comes out of a GitLab cache, and a restore can lose files
# while the runner still reports `Successfully extracted cache`.  Nothing
# downstream notices on its own: devenv decides whether to run `poetry install`
# from `.venv/poetry.lock.checksum`, which lives inside the restored payload, so
# a virtualenv missing half a package certifies itself as current and the job
# fails much later on an import.
#
# cicd/verify_venv.py asks each installed distribution's RECORD whether the
# files it wrote are still there, which is the only check that catches this:
# poetry reads what is installed from `.dist-info` metadata, so a distribution
# that keeps its metadata and loses its files is "installed" as far as
# `poetry install` is concerned.
#
# Deleting the virtualenv is what repairs it - devenv builds it again from
# poetry.lock on the next entry.  The second verification is not belt and
# braces: a freshly built virtualenv that is still short is a different fault,
# and the job should stop on it rather than carry on and fail on an import.
devenv_venv_ready() {
  if logged_step devenv-venv devenv shell -- python cicd/verify_venv.py; then
    echo "[*] The virtualenv is complete"
    return 0
  fi

  echo "[*] The virtualenv is incomplete - rebuilding it from poetry.lock" >&2
  rm -rf .venv

  if logged_step devenv-venv-rebuild devenv shell -- true \
    && logged_step devenv-venv-verify devenv shell -- python cicd/verify_venv.py; then
    echo "[*] devenv shell ready and the virtualenv complete (after rebuilding it)"
    return 0
  fi
  return 1
}
