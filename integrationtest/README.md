# Integration tests

The integration tests ensure the functionality of the existing code
by simulating interactions on the entire application.

## Local debugging

It is recommended to debug and create new integration tests in a local
environment where the tests run directly on the machine and communicate with
the application over host mapped ports.

### Prepare the local environment

The integration tests can be executed locally in the development environment with
`run-integrationtest`, and `run-bats-integrationtest` runs the `bats` suite covering `up.sh`.

**Running either is CI's job, and the user's — never an agent's or a worktree's.** Both drive the
Kubernetes cluster of whichever checkout last entered devenv, and there is one cluster per machine,
so a run started anywhere takes over the deployment somebody else is using.

## Test design: class vs. no class

The `wipe_data` fixture in `tests/conftest.py` is `scope="class"` and `autouse=True`. It purges all
queues, terminates running Celery tasks, and waits for the worker to be idle before the test runs.
The scope controls how often that cleanup happens:

- **No class (module-level functions):** `wipe_data` runs before *every* test function. Use this
  when each test needs a clean slate — e.g. it uploads files, dispatches tasks, or calls anything
  that leaves queues non-empty or state dirty for subsequent tests.
- **Class:** `wipe_data` runs once before the first test in the class, then the class shares that
  state. Use a class only when tests genuinely share a common dataset and none of them contaminate
  state for the others (e.g. a read-only search test suite that loads a fixed corpus once).

**Key rule:** if a test uploads a file, triggers a Celery pipeline, or leaves RabbitMQ queues
non-empty, it must not share a class with tests that depend on an idle worker — particularly any
test that calls a task which internally calls `wait_for_idle`. When in doubt, use module-level
functions (no class).

## When to use `disable_periodic_tasks`

Apply `pytestmark = pytest.mark.usefixtures("disable_periodic_tasks")` (or the fixture directly)
when periodic beat tasks would interfere with what the test is asserting. Specifically:

- The test calls a task that uses `wait_for_idle` — beat tasks continuously add messages to queues,
  which prevents `wait_for_idle` from ever returning `True`.
- The test inspects queue depths, task counts, or file storage contents and needs a stable
  background with no surprise writes or deletions from periodic jobs.
- The test is sensitive to the `flush_file_storage_service_task` or similar maintenance tasks
  removing objects the test just created.

You do **not** need it for tests that simply upload a file and wait for it to be indexed — those
are not affected by periodic tasks running in the background.
