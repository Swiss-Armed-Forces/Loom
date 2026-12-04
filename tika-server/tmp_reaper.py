#!/usr/bin/env python3
"""Reap scratch nobody owns from Tika's RAM-backed /tmp.

A parse that is killed - task timeout, OOM, a dropped connection - never runs its
cleanup handlers, so whatever it was writing stays behind. The leftovers accumulate
until /tmp is full, and from then on every parse fails, not just the oversized one that
started it.

The sweep deletes by default and keeps by exception, so safety comes from an entry's
age and from what processes are using, never from its name. tika-server/README.md has
why that way round, and what each half of it is holding up.
"""

import argparse
import fnmatch
import os
import shutil
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import NamedTuple

# Where the pod mounts the scratch volume, and the thresholds the chart overrides.
DEFAULT_TMP_DIR = Path("/tmp")
DEFAULT_MAX_AGE_SECONDS = 600
DEFAULT_INTERVAL_SECONDS = 60
DEFAULT_USAGE_WARN_PERCENT = 80

# The one entry that survives the sweep, along with everything below it. The running
# server's own scratch is written once at startup and never touched again, so it ages
# past any threshold while still in use. A further entry here costs what the module
# docstring buys, so it has to earn its place the same way.
KEEP_GLOB = "apache-tika-server-forked-tmp-*"

PROC_DIR = Path("/proc")

LOG_PREFIX = "tmp-reaper:"


@dataclass(frozen=True)
class ReaperSettings:
    """One sweep's thresholds, as the command line gave them."""

    tmp_dir: Path
    max_age_seconds: int
    interval_seconds: int
    usage_warn_percent: int
    once: bool


class SweepOutcome(NamedTuple):
    """What one sweep did.

    ``ran`` is false when the sweep declined to look: with nothing known to be in use,
    age is all that would be left to go on, and deleting by default makes that the
    difference between reclaiming an orphan and taking a file out from under a parse.
    """

    ran: bool
    reaped: int


def log(message: str) -> None:
    """Write one line to the pod log.

    Flushed because stdout is a pipe here, and a sidecar that logs once a minute would
    otherwise hold its output in the buffer for hours.
    """
    print(f"{LOG_PREFIX} {message}", flush=True)


def _descriptor_paths(process_dir: Path) -> set[Path]:
    """Every file the process has open, by the target of each descriptor."""
    paths: set[Path] = set()
    try:
        descriptors = list((process_dir / "fd").iterdir())
    except OSError:
        # The process exited while this was being read, or belongs to another uid.
        return paths
    for descriptor in descriptors:
        try:
            target = os.readlink(descriptor)
        except OSError:
            continue
        # Sockets and pipes read back as `socket:[...]`, and a file already unlinked
        # has ` (deleted)` appended - neither names something this sweep can reach.
        if target.startswith("/"):
            paths.add(Path(target))
    return paths


def _mapped_paths(process_dir: Path) -> set[Path]:
    """Every file the process has mapped into memory.

    A mapping outlives the descriptor that made it. HotSpot opens its perf file, maps it
    and closes the descriptor, so a descriptor-only view reports a running JVM's own
    scratch as unused and the sweep takes it.
    """
    paths: set[Path] = set()
    try:
        maps = (process_dir / "maps").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return paths
    for mapping in maps.splitlines():
        # address perms offset dev inode pathname, where the pathname is absent for an
        # anonymous mapping and bracketed for a special one such as `[heap]`.
        fields = mapping.split(maxsplit=5)
        if len(fields) == 6 and fields[5].startswith("/"):
            paths.add(Path(fields[5]))
    return paths


def in_use_paths() -> set[Path]:
    """Every path a process is using, as descriptors and as mappings alike.

    The pod shares its process namespace, which is what lets this sidecar see the tika
    server's processes rather than only its own.
    """
    paths: set[Path] = set()
    for process_dir in PROC_DIR.iterdir():
        if not process_dir.name.isdigit():
            continue
        paths |= _descriptor_paths(process_dir)
        paths |= _mapped_paths(process_dir)
    return paths


def spared_paths(in_use: set[Path]) -> set[Path]:
    """``in_use`` closed over the directories above each path.

    Removing a directory removes what is inside it, so a directory holding a file in use
    is as untouchable as the file itself.
    """
    spared: set[Path] = set(in_use)
    for path in in_use:
        spared.update(path.parents)
    return spared


def is_kept(candidate: Path, tmp_dir: Path) -> bool:
    """Whether the candidate is the server's own scratch, or sits inside it.

    Matched against the entry directly below the swept directory, so the rule covers a
    whole subtree without turning on a glob that has to span separators.
    """
    try:
        relative = candidate.relative_to(tmp_dir)
    except ValueError:
        return False
    return bool(relative.parts) and fnmatch.fnmatch(relative.parts[0], KEEP_GLOB)


def _is_older_than(candidate: Path, cutoff: float) -> bool:
    """Whether the entry itself was last modified before the cutoff.

    Per entry, and never inherited from the directory above it: a spool directory is
    reused and so carries an mtime of its own, which says nothing about the age of what
    is inside it.
    """
    try:
        return candidate.lstat().st_mtime < cutoff
    except OSError:
        # Already gone, or not ours to stat. Either way it is not this sweep's to take.
        return False


def _remove(candidate: Path) -> bool:
    """Remove one entry, a directory only once it has emptied.

    The walk reaches a directory after its contents, so one still holding entries holds
    entries that are younger than the threshold or in use. ``rmdir`` leaves those alone
    where a recursive delete would take the directory and every one of them with it.
    """
    try:
        if candidate.is_dir() and not candidate.is_symlink():
            candidate.rmdir()
        else:
            candidate.unlink()
    except OSError:
        return False
    return True


def reap(settings: ReaperSettings, spared: set[Path]) -> int:
    """Remove what is old, unused and not kept, and answer how much went."""
    cutoff = time.time() - settings.max_age_seconds
    reaped = 0
    # Bottom up, so a directory is judged once the sweep has dealt with its contents.
    # The walked directory itself is never a candidate: only entries within it are.
    for parent, directory_names, file_names in os.walk(settings.tmp_dir, topdown=False):
        for name in file_names + directory_names:
            candidate = Path(parent) / name
            if candidate in spared or is_kept(candidate, settings.tmp_dir):
                continue
            if not _is_older_than(candidate, cutoff):
                continue
            if _remove(candidate):
                reaped += 1
    return reaped


def sweep(settings: ReaperSettings, in_use: set[Path]) -> SweepOutcome:
    """Reclaim one sweep's worth of orphans, unless nothing is known to be in use.

    Deleting by default makes ``in_use`` the only thing standing between a running parse
    and ``unlink``, so a /proc that cannot be read has to stop the sweep rather than
    leave the set it is checked against empty. The reaper's own descriptors are always
    in there, which is what makes an empty set mean unreadable.
    """
    if not in_use:
        log(
            "/proc shows no open descriptors at all, so nothing can be told apart "
            "from an orphan; skipping this sweep"
        )
        return SweepOutcome(ran=False, reaped=0)
    return SweepOutcome(ran=True, reaped=reap(settings, spared_paths(in_use)))


class UsageReporter:
    """Reports how full the volume is, and only when the figure moves.

    A filesystem on its way to full is the only warning this failure gives: the parses
    that follow report a 422 that blames the document and says nothing about where the
    space went. Reported on change rather than every interval, because a volume that
    settles just above the threshold would otherwise repeat one line all day, which is
    how a line earns a filter in somebody's log viewer.
    """

    def __init__(self, tmp_dir: Path, warn_percent: int):
        self._tmp_dir = tmp_dir
        self._warn_percent = warn_percent
        self._last_reported: int | None = None

    def report(self) -> None:
        """Log the volume's usage if it has reached the threshold and changed."""
        try:
            usage = shutil.disk_usage(self._tmp_dir)
        except OSError:
            # Nothing to report on, which is not itself worth a line every interval.
            return
        if usage.total <= 0:
            return
        used_percent = round(100 * usage.used / usage.total)
        if used_percent < self._warn_percent:
            # Report the next crossing rather than treating it as already said.
            self._last_reported = None
            return
        if used_percent != self._last_reported:
            log(
                f"{self._tmp_dir} is {used_percent}% full; parses fail with "
                "'No space left on device' once it fills"
            )
            self._last_reported = used_percent


def whole_percent(value: str) -> int:
    """A usage threshold, as a whole number of percent.

    The usage report is the only alert this script raises, and a value it cannot compare
    against would switch that off while every sweep went on reporting success.
    """
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must not be negative")
    return number


def parse_args(argv: list[str] | None = None) -> ReaperSettings:
    """Read the command line the chart's `args:` hands over."""
    parser = argparse.ArgumentParser(
        description=(
            "Delete entries under TMP_DIR that are older than MAX_AGE_SECONDS and that "
            f"no process is using, keeping {KEEP_GLOB}."
        )
    )
    parser.add_argument(
        "--tmp-dir",
        type=Path,
        default=DEFAULT_TMP_DIR,
        help="the scratch volume to sweep",
    )
    parser.add_argument(
        "--max-age-seconds",
        type=int,
        default=DEFAULT_MAX_AGE_SECONDS,
        help="how old an unused entry must be before it counts as orphaned",
    )
    parser.add_argument(
        "--interval-seconds",
        type=int,
        default=DEFAULT_INTERVAL_SECONDS,
        help="how long to wait between sweeps",
    )
    parser.add_argument(
        "--usage-warn-percent",
        type=whole_percent,
        default=DEFAULT_USAGE_WARN_PERCENT,
        help="usage from which to report the volume; above 100 turns reporting off",
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="sweep a single time and exit, rather than repeating",
    )
    args = parser.parse_args(argv)
    return ReaperSettings(
        # Resolved, so that a trailing slash or a relative path cannot leave the keep
        # rule comparing against something other than what the walk produces.
        tmp_dir=args.tmp_dir.resolve(),
        max_age_seconds=args.max_age_seconds,
        interval_seconds=args.interval_seconds,
        usage_warn_percent=args.usage_warn_percent,
        once=args.once,
    )


def main(argv: list[str] | None = None) -> int:
    """Sweep until terminated, or once with ``--once``."""
    settings = parse_args(argv)
    reporter = UsageReporter(settings.tmp_dir, settings.usage_warn_percent)

    # Set during the wait rather than checked after it, so the container stops promptly
    # instead of at the end of an interval.
    stopping = threading.Event()

    def stop(_signal: int, _frame: FrameType | None) -> None:
        stopping.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)

    log(
        f"sweeping {settings.tmp_dir} every {settings.interval_seconds}s "
        f"for unused entries older than {settings.max_age_seconds}s"
    )

    while True:
        outcome = sweep(settings, in_use_paths())
        if outcome.reaped:
            log(
                f"removed {outcome.reaped} orphaned scratch entries older than "
                f"{settings.max_age_seconds}s"
            )
        reporter.report()
        if settings.once or stopping.wait(settings.interval_seconds):
            return 0


if __name__ == "__main__":
    raise SystemExit(main())
