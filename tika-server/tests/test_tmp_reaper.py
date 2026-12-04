"""Unit tests for the Tika image's scratch reaper.

The sweep deletes by default and keeps by exception, which puts the weight on the
properties no name list can provide: scratch the reaper has never heard of is still
reclaimed, and an entry a process is using is still spared. None of them is visible in a
passing deployment until the day /tmp fills, so they are what the cases below assert.

The in-use cases run against the real /proc, because what they are about is what /proc
does and does not show: a descriptor is visible there, a mapping whose descriptor was
closed is visible only in a different file, and a sweep that reads one and not the other
deletes a running JVM's own scratch.
"""

import ctypes
import os
import subprocess
import sys
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

import pytest

from tmp_reaper import (
    ReaperSettings,
    UsageReporter,
    _descriptor_paths,
    in_use_paths,
    is_kept,
    reap,
    spared_paths,
    sweep,
)

PROT_READ = 0x1
PROT_WRITE = 0x2
MAP_SHARED = 0x1
# mmap(2) answers (void *) -1, which ctypes hands back as an unsigned word.
MAP_FAILED = (1 << (ctypes.sizeof(ctypes.c_void_p) * 8)) - 1
MAPPING_SIZE = 4096

MAX_AGE_SECONDS = 60
# Comfortably past the threshold.
AGED_SECONDS = 3600

MODULE = Path(__file__).resolve().parents[1] / "tmp_reaper.py"


@pytest.fixture(name="tmp_dir")
def fixture_tmp_dir(tmp_path: Path) -> Path:
    """A scratch volume shaped like the one the tika pod mounts."""
    volume = tmp_path / "tmp"
    volume.mkdir()
    return volume


@pytest.fixture(name="settings")
def fixture_settings(tmp_dir: Path) -> ReaperSettings:
    """The thresholds the chart passes, pointed at the fixture volume."""
    return ReaperSettings(
        tmp_dir=tmp_dir,
        max_age_seconds=MAX_AGE_SECONDS,
        interval_seconds=60,
        usage_warn_percent=101,
        once=True,
    )


def age(path: Path) -> Path:
    """Backdate a path past the reaper's threshold."""
    stamp = os.stat(path).st_mtime - AGED_SECONDS
    os.utime(path, (stamp, stamp))
    return path


def write(path: Path, content: bytes = b"scratch") -> Path:
    """Write a file, creating the directories above it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


@contextmanager
def mapped_without_a_descriptor(path: Path) -> Generator[None, None, None]:
    """Map a file and close the descriptor, as HotSpot does with its perf file.

    Through libc rather than the `mmap` module: CPython's mmap object dups the
    descriptor and holds it open for its lifetime, which would leave the file listed in
    `fd/` and so spared for a reason the JVM does not give the reaper.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    libc.mmap.restype = ctypes.c_void_p
    libc.mmap.argtypes = [
        ctypes.c_void_p,
        ctypes.c_size_t,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_long,
    ]
    libc.munmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t]

    descriptor = os.open(path, os.O_RDWR)
    try:
        address = libc.mmap(
            None, MAPPING_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, descriptor, 0
        )
    finally:
        os.close(descriptor)
    if address == MAP_FAILED:
        raise OSError(ctypes.get_errno(), f"could not map {path}")
    try:
        yield
    finally:
        libc.munmap(ctypes.c_void_p(address), MAPPING_SIZE)


def test_reaps_scratch_it_has_never_heard_of(settings: ReaperSettings) -> None:
    """An orphan is reclaimed on its age, not on being a recognised name.

    The CXF request spool that filled /tmp is the case: nothing had told the reaper that
    `cxf-tmp-*` exists, so a sweep of known names went straight past the one file eating
    the filesystem, every minute, reporting success.
    """
    orphan = age(
        write(settings.tmp_dir / "cxf-tmp-6066175805908295285" / "cos3615739618471tmp")
    )

    assert reap(settings, spared=set()) == 1
    assert not orphan.exists()


def test_judges_age_below_a_directory_that_is_reused(settings: ReaperSettings) -> None:
    """A fresh parent does not shelter an orphan under it.

    The spool's directory is written to again for each request that lands in it, so its
    own mtime says nothing about the age of what is inside.
    """
    parent = settings.tmp_dir / "cxf-tmp-6066175805908295285"
    orphan = age(write(parent / "cos3615739618471tmp"))

    reap(settings, spared=set())

    assert not orphan.exists()
    assert parent.exists()


def test_spares_a_fresh_file_under_an_aged_directory(
    settings: ReaperSettings,
) -> None:
    """A directory is removed as a directory, never as its contents.

    A parent's mtime only moves when an entry is created or unlinked in it, so a child
    written to after creation leaves it stale. Reaping that parent recursively would
    take a file the sweep had just decided was too young to touch.
    """
    parent = settings.tmp_dir / "apache-tika-rendering"
    orphan = age(write(parent / "page-1.tiff"))
    fresh = write(parent / "page-2.tiff")
    age(parent)

    reap(settings, spared=set())

    assert not orphan.exists()
    assert fresh.exists()
    assert parent.exists()


def test_leaves_scratch_younger_than_the_threshold(settings: ReaperSettings) -> None:
    """A parse in flight writes files that are new, and keeps needing them."""
    fresh = write(settings.tmp_dir / "magick-aB3xY" / "convert.miff")

    assert reap(settings, spared=set()) == 0
    assert fresh.exists()


def test_keeps_the_running_servers_own_scratch(settings: ReaperSettings) -> None:
    """The one exclusion, and everything below it.

    tika-server writes this directory once at startup and never touches it again, so it
    ages past any threshold while the server is still using it. The near-miss name
    reaped in the same sweep is what holds the rule to `KEEP_GLOB` rather than to
    anything else about the shape.
    """
    kept = age(write(settings.tmp_dir / "apache-tika-server-forked-tmp-7" / "fork.tmp"))
    age(kept.parent)
    near_miss = age(
        write(settings.tmp_dir / "apache-tika-server-forked-7" / "fork.tmp")
    )
    age(near_miss.parent)

    reap(settings, spared=set())

    assert kept.exists()
    assert kept.parent.exists()
    assert not near_miss.exists()


def test_the_keep_rule_covers_a_whole_subtree(tmp_dir: Path) -> None:
    """Matched on the entry below the volume, so depth does not escape it."""
    assert is_kept(tmp_dir / "apache-tika-server-forked-tmp-7", tmp_dir)
    assert is_kept(tmp_dir / "apache-tika-server-forked-tmp-7" / "deep" / "f", tmp_dir)
    assert not is_kept(tmp_dir / "cxf-tmp-7" / "cos1tmp", tmp_dir)


def test_spares_an_entry_a_process_holds_open(settings: ReaperSettings) -> None:
    """Age alone would take a file out from under a parse that is still running.

    Deleting by default means names protect nothing, so what a parse is working on has
    to be recognised as in use - including the directory it sits in, which goes with
    the file. The sibling makes this about the descriptor rather than about the shape:
    both files are the same age under the same aged directory, and only one is held.
    """
    parent = settings.tmp_dir / "apache-tika-rendering"
    in_use = age(write(parent / "page-1.tiff"))
    orphan = age(write(parent / "page-2.tiff"))
    age(parent)

    with in_use.open("rb"):
        reap(settings, spared_paths(in_use_paths()))

    assert in_use.exists()
    assert parent.exists()
    assert not orphan.exists()


def test_spares_a_file_only_a_mapping_holds(settings: ReaperSettings) -> None:
    """A descriptor-only view of /proc misses what a JVM is using.

    HotSpot opens `hsperfdata_<user>/<pid>`, maps it and closes the descriptor, and
    goes on writing through the mapping - which does not move the mtime either. So the
    file is both invisible in `fd/` and old enough to reap, and deleting it costs
    jcmd, jstat and jps their view of the very process being diagnosed.
    """
    perf_file = age(
        write(settings.tmp_dir / "hsperfdata_loom" / "7", b"\0" * MAPPING_SIZE)
    )
    age(perf_file.parent)

    with mapped_without_a_descriptor(perf_file):
        # The premise, asserted rather than assumed: nothing holds a descriptor to
        # this file, so a sweep reading only `fd/` has no reason to spare it.
        assert perf_file not in _descriptor_paths(Path("/proc/self"))

        reap(settings, spared_paths(in_use_paths()))

    assert perf_file.exists()


def test_a_sweep_that_cannot_see_what_is_in_use_does_not_run(
    settings: ReaperSettings,
) -> None:
    """An unreadable /proc must stop the sweep, not empty the set it checks against.

    Every mode of failing to read /proc - a dropped process namespace, hidepid, a
    ptrace_scope that forbids it - arrives here as an empty set. Sweeping on it would
    delete live scratch by age alone while logging exactly what a healthy run logs.
    """
    orphan = age(write(settings.tmp_dir / "cxf-tmp-7" / "cos1tmp"))

    outcome = sweep(settings, in_use=set())

    assert outcome.ran is False
    assert outcome.reaped == 0
    assert orphan.exists()


def test_reports_the_volume_once_until_the_figure_moves(
    tmp_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A volume settled above the threshold is worth one line, not one per interval."""
    reporter = UsageReporter(tmp_dir, warn_percent=0)

    reporter.report()
    first = capsys.readouterr().out
    reporter.report()
    second = capsys.readouterr().out

    assert f"{tmp_dir} is " in first and "% full" in first
    assert second == ""


def test_a_threshold_it_cannot_compare_against_is_refused(tmp_dir: Path) -> None:
    """The report is the only alert here, and a bad value would switch it off.

    Rejected at the command line rather than at the comparison: the chart renders this
    value straight out of `values.yaml`, so the container has to fail to start rather
    than run on with one broken comparison per sweep.
    """
    result = subprocess.run(
        [
            sys.executable,
            str(MODULE),
            "--tmp-dir",
            str(tmp_dir),
            "--usage-warn-percent",
            "eighty",
            "--once",
        ],
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode != 0
    assert "--usage-warn-percent" in result.stderr
