import asyncio
import gc
import logging
import os
import queue
import signal
import threading
from abc import ABC, abstractmethod
from collections import deque
from dataclasses import dataclass
from functools import wraps
from threading import Thread
from time import monotonic, sleep
from typing import (
    Any,
    Callable,
    ClassVar,
    Concatenate,
    Generic,
    ParamSpec,
    TypeVar,
)
from uuid import UUID

from celery.signals import worker_process_shutdown
from common.models.base_repository import (
    BaseRepository,
    RepositoryObject,
    RepositoryObjectT,
)
from common.utils.cgroup_memory_limit import is_memory_pressure

from worker.settings import settings

logger = logging.getLogger(__name__)

PERSISTER_EVICTION_GC_RUN = 10

# ParamSpec for mutation function parameters (after obj)
P = ParamSpec("P")

# TypeVar for the repository object type in mutation decorator
MutationObjT = TypeVar("MutationObjT", bound=RepositoryObject)


def mutation(
    fn: Callable[Concatenate[MutationObjT, P], None],
) -> Callable[Concatenate["PersisterBase[MutationObjT]", P], None]:
    """Decorator that converts a mutation function into a persister method.

    Transforms a function of the form:
        def set_state(obj: File, state: str):
            obj.state = state

    Into a method that automatically submits the mutation to the actor queue:
        persister.set_state("done")

    Type transformation:
        Input:  (obj: File, state: str) -> None
        Output: (self: PersisterBase[File], state: str) -> None

    The decorated function:
    - Takes the object as its first parameter (after self is removed)
    - All other parameters are passed from the method call
    - Gets wrapped into a closure that captures arguments at call time
    - Is submitted to the worker queue for the object

    Safety guarantees:
    - Arguments are captured at call time (no late binding issues)
    - Mutation is applied only by the owning worker
    - Replay-safe: closures can be re-applied on conflict recovery
    """

    @wraps(fn)
    def wrapper(
        self: "PersisterBase[MutationObjT]", *args: P.args, **kwargs: P.kwargs
    ) -> None:
        def apply(obj: MutationObjT) -> None:
            fn(obj, *args, **kwargs)

        self.submit(_ObjectMutation(object_id=self.object_id, mutation_fn=apply))

    return wrapper


class WorkerShuttingDownError(Exception):
    """Raised when a mutation is submitted to a worker that is shutting down.

    Celery tasks should set autoretry_for=(WorkerShuttingDownError,) so that the task is
    requeued and picked up by another worker process.
    """


class _ObjectState(Generic[RepositoryObjectT]):
    """State for a single tracked object (worker-internal)."""

    def __init__(
        self,
        obj: RepositoryObjectT,
        now: float,
    ) -> None:
        self._obj = obj
        self._last_update_ts = now
        self._first_update_ts: float | None = None
        self._replay_log: list[Callable[[RepositoryObjectT], None]] = []
        self._recovery_attempts = 0
        self._has_error = False

    @property
    def obj(self) -> RepositoryObjectT:
        """The cached repository object (read-only)."""
        return self._obj

    @property
    def last_update_ts(self) -> float:
        """Timestamp of last mutation or object replacement (read-only)."""
        return self._last_update_ts

    @property
    def first_update_ts(self) -> float | None:
        """Timestamp of first unsaved mutation, None if no pending mutations (read-
        only)."""
        return self._first_update_ts

    @property
    def recovery_attempts(self) -> int:
        """Count of recovery attempts (read-only)."""
        return self._recovery_attempts

    def increment_recovery_attempts(self) -> None:
        """Increment recovery attempt counter.

        Call BEFORE attempting recovery.
        """
        self._recovery_attempts += 1

    @property
    def has_pending_mutations(self) -> bool:
        """True if there are mutations waiting to be saved."""
        return bool(self._replay_log)

    @property
    def has_error(self) -> bool:
        """True if object had an error during last save attempt."""
        return self._has_error

    def mark_error(self) -> None:
        """Mark this object as having a save error."""
        self._has_error = True

    def apply_mutation(
        self,
        mutation_fn: Callable[[RepositoryObjectT], None],
        now: float,
    ) -> None:
        """Apply a mutation to the object and record it for replay."""
        mutation_fn(self._obj)
        self._replay_log.append(mutation_fn)
        self._last_update_ts = now
        if self._first_update_ts is None:
            self._first_update_ts = now

    def replace_obj(self, new_obj: RepositoryObjectT, now: float) -> None:
        """Replace the object and replay pending mutations.

        Updates timestamps to trigger a new save attempt (used for error recovery).
        Clears error flag. Note: caller must increment recovery_attempts before calling.
        """
        self._obj = new_obj
        for fn in self._replay_log:
            fn(self._obj)
        self._first_update_ts = now
        self._last_update_ts = now
        self._has_error = False

    def mark_saved(self) -> None:
        """Mark mutations as successfully saved.

        Clears replay log, resets recovery_attempts, and clears error flag.
        """
        self._replay_log.clear()
        self._first_update_ts = None
        self._recovery_attempts = 0
        self._has_error = False


@dataclass
class _ObjectMutation(Generic[RepositoryObjectT]):
    object_id: UUID
    mutation_fn: Callable[[RepositoryObjectT], None]


class GlobalPersisterWorker(Generic[RepositoryObjectT]):
    """Manages a single global worker that batches and persists mutations.

    Thread-safe submission via stdlib queue.Queue. Worker loop runs in a dedicated event
    loop thread. Supports graceful shutdown by calling shutdown() directly.
    """

    # No lock needed: Celery prefork pool uses separate processes, each single-threaded
    _instance_counter: ClassVar[int] = 0
    _instances: ClassVar[
        dict[type[BaseRepository[Any]], "GlobalPersisterWorker[Any]"]
    ] = {}

    @classmethod
    def get_or_create(
        cls, repository: BaseRepository[RepositoryObjectT]
    ) -> "GlobalPersisterWorker[RepositoryObjectT]":
        """Get or create the worker for the given repository type.

        All persisters backed by the same repository type share one worker, one queue,
        and one object cache. This prevents last-write-wins races when multiple
        persister classes mutate the same repository objects.
        """
        repo_type = type(repository)
        worker = cls._instances.get(repo_type)
        if worker is None:
            worker = cls(repository)
            cls._instances[repo_type] = worker
        return worker

    def __init__(self, repository: BaseRepository[RepositoryObjectT]):
        self._repository = repository

        # Create unique instance ID
        GlobalPersisterWorker._instance_counter += 1
        instance_id = GlobalPersisterWorker._instance_counter

        # Create instance-specific logger
        repo_name = type(repository).__name__
        self._logger = logging.getLogger(f"{__name__}.{repo_name}.{instance_id}")

        self._mutation_queue: queue.Queue[_ObjectMutation] = queue.Queue()
        self._loop = asyncio.new_event_loop()
        self._shutdown_event = threading.Event()

        def run():
            asyncio.set_event_loop(self._loop)
            self._loop.run_forever()

        self._loop_thread = Thread(target=run, daemon=False)
        self._loop_thread.start()
        self._worker_result = asyncio.run_coroutine_threadsafe(
            self._worker_loop(), self._loop
        )

        worker_process_shutdown.connect(self._on_worker_shutdown, weak=False)

    def submit(self, object_mutation: _ObjectMutation[RepositoryObjectT]) -> None:
        """Submit a mutation.

        Thread-safe.

        Blocks if the container is under memory pressure to give the worker time to
        drain the queue and evict cached objects. Raises WorkerShuttingDownError if the
        worker is shutting down or if memory pressure persists beyond
        persister_submit_timeout.
        """
        if self._shutdown_event.is_set():
            raise WorkerShuttingDownError(
                "Worker is shutting down, "
                f"cannot accept mutation for {object_mutation.object_id}"
            )

        self._wait_for_memory_pressure()
        self._mutation_queue.put(object_mutation)

    async def _worker_loop(self) -> None:
        """Single global worker.

        Runs until shutdown is signaled via _shutdown_event, then performs a final flush
        before returning.
        """
        objects: dict[UUID, _ObjectState[RepositoryObjectT]] = {}
        object_mutations: deque[_ObjectMutation[RepositoryObjectT]] = deque()
        now = monotonic()

        while not self._shutdown_event.is_set():
            try:
                # Debounce - interruptible by shutdown signal
                before_sleep = monotonic()
                sleep_time = max(
                    0, settings.persister_debounce_window - (before_sleep - now)
                )
                await asyncio.sleep(sleep_time)
                if self._shutdown_event.is_set():
                    break

                # Update now
                now = monotonic()

                # Drain mutations from queue
                while True:
                    try:
                        object_mutations.append(self._mutation_queue.get_nowait())
                    except queue.Empty:
                        break

                # Apply mutations (may defer some if under memory pressure)
                # Pop mutations as we process them so they're removed from the list.
                # If an exception occurs, already-processed mutations won't be retried.
                deferred_mutations = 0
                len_object_mutations = len(object_mutations)
                while object_mutations:
                    object_mutation = object_mutations.popleft()
                    # One failing mutation closure must not cost the flush, the error
                    # recovery and the stale sweep of every other object in the cycle.
                    try:
                        applied_mutation = await self._apply_mutation(
                            now, objects, object_mutation
                        )
                    except Exception:  # pylint: disable=broad-exception-caught
                        self._logger.exception(
                            "Error applying mutation for %s, skipping it",
                            object_mutation.object_id,
                        )
                        continue
                    if not applied_mutation:
                        self._mutation_queue.put(object_mutation)
                        deferred_mutations += 1
                self._logger.info(
                    "Applied %d mutations, deferred: %d, cached objects: %d",
                    len_object_mutations - deferred_mutations,
                    deferred_mutations,
                    len(objects),
                )

                # Flush
                await self._flush_all_ready(now, objects)

                # Handle errors
                await self._handle_errors(now, objects)

                # Forget
                await self._forget_stale(now, objects)

            except Exception:  # pylint: disable=broad-exception-caught
                self._logger.exception("Error in global worker loop, continuing...")

        await self._shutdown_flush(object_mutations, objects)

    async def _shutdown_flush(
        self,
        object_mutations: deque[_ObjectMutation[RepositoryObjectT]],
        objects: dict[UUID, _ObjectState[RepositoryObjectT]],
    ) -> None:
        """Drain queue, apply all pending mutations, and force-flush everything.

        Called once after the worker loop exits. Best-effort: errors are logged but do
        not abort the flush.
        """
        self._logger.info("Shutdown: draining queue and flushing all objects...")
        # Drain any remaining queue items
        while True:
            try:
                object_mutations.append(self._mutation_queue.get_nowait())
            except queue.Empty:
                break

        # Apply all pending mutations (best-effort, log and skip on error)
        now = monotonic()
        while object_mutations:
            om = object_mutations.popleft()
            try:
                await self._apply_mutation(now, objects, om)
            except Exception:  # pylint: disable=broad-exception-caught
                self._logger.exception(
                    "Shutdown: error applying mutation for %s", om.object_id
                )

        # Force-flush all objects with pending mutations (bypass debounce)
        await self._flush_all_forced(objects)

        # One round of error recovery, then a second forced flush
        await self._handle_errors(monotonic(), objects)
        await self._flush_all_forced(objects)

        self._logger.info("Shutdown: worker loop exited cleanly")

    async def _apply_mutation(
        self,
        now: float,
        objects: dict[UUID, _ObjectState[RepositoryObjectT]],
        object_mutation: _ObjectMutation,
    ) -> bool:
        """Apply mutation to object, lazy-loading if needed.

        Returns False (and re-queues the mutation) if the object is not cached and
        memory pressure is detected. Always loads if the cache is empty to prevent
        deadlocks.
        """
        state = objects.get(object_mutation.object_id)

        if state is None:
            # Check memory pressure, but always allow load if cache is empty
            if len(objects) > 0 and is_memory_pressure():
                return False

            # Load the object complete, with no source filter: the flush writes the
            # whole document back, so a field this read did not fetch would be
            # persisted as the default the model gives it.
            obj = await asyncio.to_thread(
                self._repository.get_by_id, object_mutation.object_id
            )
            if obj is None:
                self._logger.warning("Object %s not found", object_mutation.object_id)
                return True

            state = _ObjectState(obj=obj, now=now)
            objects[object_mutation.object_id] = state

        # Apply mutation to cached object
        state.apply_mutation(object_mutation.mutation_fn, now)
        return True

    async def _flush_all_ready(
        self, now: float, objects: dict[UUID, _ObjectState[RepositoryObjectT]]
    ) -> None:
        """Flush objects ready for persistence using bulk_save."""
        objects_to_save: list[RepositoryObjectT] = []

        for state in objects.values():
            if state.first_update_ts is None:
                # No unflushed updates
                continue
            debounce_deadline = (
                state.last_update_ts + settings.persister_debounce_window
            )
            max_deadline = state.first_update_ts + settings.persister_max_delay
            if now >= debounce_deadline or now >= max_deadline:
                objects_to_save.append(state.obj)

        if not objects_to_save:
            return

        results = await asyncio.to_thread(
            lambda: list(self._repository.bulk_save(objects_to_save))
        )

        for op_result in results:
            obj_id = op_result.object_id
            state = objects[obj_id]

            if op_result.success:
                self._logger.debug("Saved object %s", obj_id)
                state.mark_saved()
            else:
                self._logger.warning("Failed to save %s: %s", obj_id, op_result.error)
                state.mark_error()

    async def _flush_all_forced(
        self, objects: dict[UUID, _ObjectState[RepositoryObjectT]]
    ) -> None:
        """Flush all objects with pending mutations, ignoring debounce timing.

        Used during shutdown to guarantee no buffered mutations are lost.
        """
        objects_to_save = [
            state.obj for state in objects.values() if state.has_pending_mutations
        ]
        if not objects_to_save:
            return

        results = await asyncio.to_thread(
            lambda: list(self._repository.bulk_save(objects_to_save))
        )
        for op_result in results:
            obj_id = op_result.object_id
            state = objects[obj_id]
            if op_result.success:
                self._logger.debug("Shutdown flush: saved %s", obj_id)
                state.mark_saved()
            else:
                self._logger.warning(
                    "Shutdown flush: failed %s: %s", obj_id, op_result.error
                )
                state.mark_error()

    async def _handle_errors(
        self,
        now: float,
        objects: dict[UUID, _ObjectState[RepositoryObjectT]],
    ) -> None:
        """Handle all objects marked with errors by reloading and retrying.

        Each object is handled independently - exceptions don't affect other objects.
        Counter is incremented BEFORE recovery attempt to prevent infinite loops.
        """
        # Collect IDs first to avoid modifying dict during iteration
        error_ids = [obj_id for obj_id, state in objects.items() if state.has_error]

        for obj_id in error_ids:
            state = objects[obj_id]

            # Increment BEFORE recovery attempt (prevents infinite loop on exception)
            state.increment_recovery_attempts()

            # Check max retries (after increment)
            if state.recovery_attempts > settings.persister_save_max_retries:
                self._logger.error("Max recovery retries exceeded for %s", obj_id)
                objects.pop(obj_id)
                continue

            # Reload from repository
            reloaded_obj = await asyncio.to_thread(self._repository.get_by_id, obj_id)

            if reloaded_obj is None:
                objects.pop(obj_id)
                self._logger.warning(
                    "Object %s disappeared during error recovery", obj_id
                )
                continue

            # Replace object and replay mutations (clears error flag)
            state.replace_obj(reloaded_obj, now)

            self._logger.info(
                "Recovery for %s (attempt %d/%d)",
                obj_id,
                state.recovery_attempts,
                settings.persister_save_max_retries,
            )

    async def _forget_stale(
        self, now: float, objects: dict[UUID, _ObjectState[RepositoryObjectT]]
    ) -> None:
        """Remove stale objects to free memory."""
        cutoff_time = now - (
            settings.persister_max_delay
            * settings.persister_max_delay_forget_multiplier
        )

        stale_ids = []
        for obj_id, state in objects.items():
            if state.last_update_ts < cutoff_time and not state.has_pending_mutations:
                stale_ids.append(obj_id)

        for obj_id in stale_ids:
            objects.pop(obj_id)
            self._logger.debug("Forgot stale object %s", obj_id)

        # LRU eviction if under memory pressure (after flush cleared replay logs)
        if is_memory_pressure():
            # Sort by last_update_ts (oldest first), evict those without pending mutations
            evictable = [
                (obj_id, state)
                for obj_id, state in objects.items()
                if not state.has_pending_mutations
            ]
            evictable.sort(key=lambda x: x[1].last_update_ts)

            evicted_count = 0
            for obj_id, _ in evictable:
                # Run GC periodically to actually free memory and check pressure
                if evicted_count % PERSISTER_EVICTION_GC_RUN == 0:
                    gc.collect()
                if not is_memory_pressure():
                    break
                objects.pop(obj_id)
                evicted_count += 1
                self._logger.debug("Evicted object %s (LRU)", obj_id)

    def _wait_for_memory_pressure(self) -> None:
        """Block while under memory pressure, then return when pressure is relieved.

        Calls gc.collect() on first detection. Sends SIGTERM to trigger a Celery warm
        shutdown and raises WorkerShuttingDownError if pressure persists beyond
        persister_memory_pressure_timeout.
        """
        memory_pressure_start: float | None = None
        while is_memory_pressure():
            if self._shutdown_event.is_set():
                raise WorkerShuttingDownError(
                    "Worker is shutting down during memory pressure wait"
                )
            now = monotonic()
            if memory_pressure_start is None:
                memory_pressure_start = now
                gc.collect()
            elapsed = now - memory_pressure_start
            if elapsed >= settings.persister_memory_pressure_timeout:
                logger.error(
                    "Memory pressure persisted for %.1fs (timeout=%.1fs), shutting down worker",
                    elapsed,
                    settings.persister_memory_pressure_timeout,
                )
                os.kill(os.getpid(), signal.SIGTERM)
                raise WorkerShuttingDownError(
                    f"Memory pressure timeout exceeded after {elapsed:.1f}s"
                )
            logger.warning(
                "Memory pressure detected: deferring mutation submit (%.1fs/%.1fs)",
                elapsed,
                settings.persister_memory_pressure_timeout,
            )
            sleep(settings.persister_debounce_window)

    def _on_worker_shutdown(self, **__: object) -> None:
        """Celery worker_process_shutdown signal handler."""
        self._logger.info(
            "worker_process_shutdown received, initiating graceful shutdown"
        )
        self.shutdown()

    def shutdown(self, timeout: float = 30.0) -> None:
        """Stop the worker: drain queue, flush all pending mutations, stop event loop
        thread.

        Blocks until the worker loop has exited and the thread has been joined. Safe to
        call from any thread.
        """
        self._shutdown_event.set()

        # Wait for _worker_loop coroutine to complete (performs the final flush internally)
        try:
            self._worker_result.result(timeout=timeout)
        except Exception:  # pylint: disable=broad-exception-caught
            self._logger.exception("Shutdown: worker loop raised an exception")

        # Stop the event loop and wait for the thread to exit
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._loop_thread.join(timeout=5.0)
        if self._loop_thread.is_alive():
            self._logger.error("Shutdown: loop thread did not exit within timeout")


class PersisterBase(ABC, Generic[RepositoryObjectT]):
    """Base class for persisters.

    Delegates to GlobalPersisterWorker.
    """

    @classmethod
    @abstractmethod
    def get_repository(cls) -> BaseRepository[RepositoryObjectT]:
        pass

    @classmethod
    def submit(cls, object_mutation: _ObjectMutation[RepositoryObjectT]) -> None:
        """Submit a mutation to the global worker."""
        GlobalPersisterWorker.get_or_create(cls.get_repository()).submit(
            object_mutation
        )

    def __init__(self, object_id: UUID):
        self._object_id = object_id

    @property
    def object_id(self) -> UUID:
        """The ID of the object being persisted."""
        return self._object_id
