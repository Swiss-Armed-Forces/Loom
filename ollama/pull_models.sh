#!/bin/sh
# Pulls the models named in LLM_MODELS, a space-separated list, into this
# stage's ollama store.
#
# The pull's own output goes to a file rather than to the build log. `ollama
# pull` redraws a progress bar about ten times a second, which for a
# multi-gigabyte model fills GitLab's 4 MiB job log; past that limit the runner
# collects no further output and the server eventually fails the job as silent
# (`no_updates_running`). A heartbeat line a minute keeps the trace updating
# without the bar, and the captured output is printed when a pull fails.

set -eu

readonly PULL_LOG="/tmp/ollama-pull.log"
readonly SERVER_TIMEOUT_SECONDS=30
readonly HEARTBEAT_INTERVAL_SECONDS=60
readonly MODEL_STORE="/root/.ollama/models"

# The one modification time every entry in the shipped store carries. Any fixed
# value does; this one is the start of the epoch, so it is obviously not a time
# anything was written at.
readonly STORE_TIMESTAMP="@0"

# `ollama ps` answers only once the server is up, which keeps the readiness
# probe to the binary this stage already has rather than an installed curl.
start_server() {
  ollama serve >/dev/null 2>&1 &
  server_pid="${!}"
  remaining="${SERVER_TIMEOUT_SECONDS}"
  while ! ollama ps >/dev/null 2>&1; do
    if [ "${remaining}" -le 0 ]; then
      echo "ERROR: ollama server failed to start" >&2
      exit 1
    fi
    remaining=$((remaining - 1))
    sleep 1
  done
}

# Waits for the server to be reaped, so that nothing writes to the store once
# this returns. `ollama ps` going quiet is not that point: `ollama serve` closes
# its listener on SIGTERM and only then drains in-flight work and unloads
# runners, so writes still land after the probe stops answering. `wait` on the
# pid the shell started answers for the process rather than for the port.
stop_server() {
  kill "${server_pid}" 2>/dev/null || true
  wait "${server_pid}" 2>/dev/null || true
}

# Gives every entry in the store one fixed modification time, which is what
# makes the shipped layer reproducible -- see ollama/README.md. The starting
# point is included deliberately: the store's own directory carries a pull time
# too, so this must not be narrowed to `-type f`.
normalise_timestamps() {
  find "${MODEL_STORE}" -exec touch -h -d "${STORE_TIMESTAMP}" {} +
}

heartbeat() {
  while true; do
    sleep "${HEARTBEAT_INTERVAL_SECONDS}"
    echo "  ... still pulling ${1}"
  done
}

pull_model() {
  echo "pulling ${1}"
  heartbeat "${1}" &
  heartbeat_pid="${!}"

  if ollama pull "${1}" >"${PULL_LOG}" 2>&1; then
    kill "${heartbeat_pid}" 2>/dev/null || true
    echo "pulled ${1}"
    return 0
  fi

  kill "${heartbeat_pid}" 2>/dev/null || true
  echo "ERROR: failed to pull ${1}" >&2
  tail -c 4096 "${PULL_LOG}" >&2
  exit 1
}

LLM_MODELS="${LLM_MODELS:?LLM_MODELS must name at least one model}"

start_server
for model in ${LLM_MODELS}; do
  pull_model "${model}"
done

# Order matters: the server writes to the store while it runs, so a write landing
# after the timestamps are fixed would put the build's own time back into them.
stop_server
normalise_timestamps
