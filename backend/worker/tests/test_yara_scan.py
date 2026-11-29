import hashlib
from collections.abc import Iterator
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest
import yara_x
from celery import chain
from common.file.file_repository import File, FilePurePath
from common.services.lazybytes_service import InMemoryTempLazyBytesService

from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.tasks.yara_scan import (
    Ruleset,
    YaraFileInfo,
    _configured_ruleset,
    compile_ruleset,
    noop,
    persist_yara_tags_task,
    scan,
    scan_cache_key,
    scan_file_content,
    scan_signature,
    signature,
    yara_scan_task,
)
from worker.settings import Settings, settings

# Two rules the tests below write into a directory of their own: one over a string and
# one over a magic header, which between them cover the text and the binary side of a
# scan. The deployment's fixture rules in charts/values-development.yaml are a separate
# set, queried by name from a cluster by integrationtest/tests/yara_scan_test.py;
# nothing here reads them, and neither set constrains the other.
MATCHING_RULE = """\
rule Loom_Fixture_Marker
{
    strings:
        $marker = "LOOM_YARA_FIXTURE"
    condition:
        $marker
}
"""

MAGIC_HEADER_RULE = """\
rule Loom_Fixture_MZ_Header
{
    strings:
        $mz = { 4D 5A }
    condition:
        $mz at 0
}
"""

FIXTURE_RULE_IDENTIFIERS = {"Loom_Fixture_Marker", "Loom_Fixture_MZ_Header"}

SCAN_TIMEOUT_SECONDS = 60

YARA_SETTINGS = (
    "yara_rules_directory",
    "yara_scan_max_file_size_bytes",
    "skip_yara_scan_while_indexing",
)


def bound_task(*, is_last_attempt: bool = False) -> FileIndexingTask:
    """Stand in for the ``self`` of a bound task.

    ``BaseTask.is_last_attempt`` reads the live retry state, which only exists inside a
    worker, so the attribute is set directly here.
    """
    task = MagicMock(spec=FileIndexingTask)
    task.is_last_attempt = is_last_attempt
    return cast(FileIndexingTask, task)


def file_info_for(content: bytes) -> YaraFileInfo:
    """The scan cache is keyed on the digest, so it has to be the digest of the
    bytes."""
    return YaraFileInfo(
        sha256=hashlib.sha256(content).hexdigest(),
        full_name="sample.bin",
        size=len(content),
    )


@pytest.fixture(name="rules_dir")
def rules_dir_fixture(tmp_path: Path) -> Path:
    # quillet
    directory = tmp_path / "yara-rules"
    directory.mkdir()
    (directory / "marker.yar").write_text(MATCHING_RULE)
    (directory / "header.yara").write_text(MAGIC_HEADER_RULE)
    return directory


@pytest.fixture(name="ruleset")
def ruleset_fixture(rules_dir: Path) -> Ruleset:
    ruleset = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS)
    assert ruleset is not None
    return ruleset


@pytest.fixture(name="worker_settings")
def worker_settings_fixture() -> Iterator[Settings]:
    """The settings ``yara_scan_task`` reads, restored after the test.

    The task reads them rather than taking them as arguments, because the process that
    dispatches the chain is not the one that scans. ``settings`` is process-wide, so
    what one test leaves on it decides the next.
    """
    saved = {name: getattr(settings, name) for name in YARA_SETTINGS}
    yield settings
    for name, value in saved.items():
        setattr(settings, name, value)


@pytest.fixture(autouse=True)
def forget_the_compiled_ruleset():
    """`get_ruleset` memoises for the lifetime of the process, so a test that reaches it
    leaves its verdict behind for every test after it."""
    yield
    _configured_ruleset.cache_clear()


def test_compile_ruleset_without_a_directory(tmp_path: Path):
    assert compile_ruleset(tmp_path / "absent", SCAN_TIMEOUT_SECONDS) is None


def test_compile_ruleset_of_an_empty_directory(tmp_path: Path):
    # What the chart's default `yara_rules: {}` mounts: the ConfigMap renders with no
    # data keys, so the worker finds the directory and nothing in it.
    assert compile_ruleset(tmp_path, SCAN_TIMEOUT_SECONDS) is None


def test_compile_ruleset_where_no_rule_compiles(tmp_path: Path):
    # None rather than an empty rule set: scanning against no rule at all would
    # report every file in the deployment as "scanned, and nothing matched".
    (tmp_path / "broken.yar").write_text("this is not YARA source")

    assert compile_ruleset(tmp_path, SCAN_TIMEOUT_SECONDS) is None


def test_compile_ruleset_ignores_other_files_and_sources_that_do_not_compile(
    rules_dir: Path,
):
    (rules_dir / "notes.txt").write_text("this is not YARA source")
    (rules_dir / "broken.yar").write_text("this is not YARA source either")

    ruleset = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS)

    assert ruleset is not None
    assert {rule.identifier for rule in ruleset.rules} == FIXTURE_RULE_IDENTIFIERS


def test_compile_ruleset_reads_a_suffix_in_any_case(tmp_path: Path):
    # A rule set baked into the worker image comes as its vendor shipped it.
    (tmp_path / "marker.YAR").write_text(MATCHING_RULE)

    ruleset = compile_ruleset(tmp_path, SCAN_TIMEOUT_SECONDS)

    assert ruleset is not None


def test_compile_ruleset_leaves_out_a_rule_file_that_is_not_utf8(rules_dir: Path):
    # Decoded with replacement it would compile into a pattern over U+FFFD, load
    # without complaint and never fire.
    (rules_dir / "latin1.yar").write_bytes(
        'rule Loom_Latin1 { strings: $s = "\xe9\xe9\xe9" condition: $s }'.encode(
            "latin-1"
        )
    )

    ruleset = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS)

    assert ruleset is not None
    assert {rule.identifier for rule in ruleset.rules} == FIXTURE_RULE_IDENTIFIERS


def test_compile_ruleset_reads_a_rule_file_with_a_byte_order_mark(tmp_path: Path):
    # Vendor and Windows-authored rule files routinely carry one, and yara-x rejects
    # a leading U+FEFF as a syntax error that takes the whole file with it.
    (tmp_path / "marker.yar").write_bytes(MATCHING_RULE.encode("utf-8-sig"))

    ruleset = compile_ruleset(tmp_path, SCAN_TIMEOUT_SECONDS)

    assert ruleset is not None
    assert {rule.identifier for rule in ruleset.rules} == {"Loom_Fixture_Marker"}


def test_compile_ruleset_keeps_the_rules_beside_a_refused_include(tmp_path: Path):
    # Includes are compiled off, so a multi-file set whose index.yar is nothing but
    # includes has to keep loading: every file in the directory is a source of its
    # own, and the refused include may not take the rules beside it down with it.
    (tmp_path / "index.yar").write_text(
        f'include "header.yara"\n{MATCHING_RULE}',
    )
    (tmp_path / "header.yara").write_text(MAGIC_HEADER_RULE)

    ruleset = compile_ruleset(tmp_path, SCAN_TIMEOUT_SECONDS)

    assert ruleset is not None
    assert {rule.identifier for rule in ruleset.rules} == FIXTURE_RULE_IDENTIFIERS


def test_fingerprint_follows_the_rule_sources(rules_dir: Path):
    before = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS)
    unchanged = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS)
    (rules_dir / "marker.yar").write_text(MATCHING_RULE.replace("FIXTURE", "OTHER"))
    after = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS)

    assert before is not None and unchanged is not None and after is not None
    # Stability is the half the scan cache depends on: an unchanged rule set has to
    # keep handing back verdicts reached under it.
    assert before.fingerprint == unchanged.fingerprint
    assert before.fingerprint != after.fingerprint


def test_fingerprint_follows_the_recording_cap(rules_dir: Path):
    # The cap changes what matches, so a verdict reached under one must not be handed
    # back under another.
    lenient = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS, 1_000)
    strict = compile_ruleset(rules_dir, SCAN_TIMEOUT_SECONDS, 10)

    assert lenient is not None and strict is not None
    assert lenient.fingerprint != strict.fingerprint


def test_the_recording_cap_bounds_a_counting_condition(
    tmp_path: Path, lazybytes_service_inmemory: InMemoryTempLazyBytesService
):
    # The cap's one semantic cost: `#a > N` is decided on what was recorded, so a rule
    # counting at or above the cap stops firing.
    (tmp_path / "counting.yar").write_text(
        'rule Loom_Fixture_Counting { strings: $a = "ab" condition: #a > 2 }'
    )
    content = b"ababababab"
    file_content = lazybytes_service_inmemory.from_bytes(content)
    file_info = file_info_for(content)

    lenient = compile_ruleset(tmp_path, SCAN_TIMEOUT_SECONDS, 10)
    strict = compile_ruleset(tmp_path, SCAN_TIMEOUT_SECONDS, 2)

    assert lenient is not None and strict is not None
    assert scan_file_content(file_content, file_info, lenient) == [
        "Loom_Fixture_Counting"
    ]
    assert scan_file_content(file_content, file_info, strict) == []


def test_the_scan_cache_key_separates_two_rule_sets(
    ruleset: Ruleset, lazybytes_service_inmemory: InMemoryTempLazyBytesService
):
    # The same bytes under two rule sets are two different questions, and handing
    # back one answer for the other is what the fingerprint in the key prevents.
    other = ruleset._replace(fingerprint="a different rule set")
    file_content = lazybytes_service_inmemory.from_bytes(b"xy")
    file_info = file_info_for(b"xy")

    assert scan_cache_key(file_content, file_info, ruleset) != scan_cache_key(
        file_content, file_info, other
    )
    # The other half of the key: two files scanned against one rule set are two
    # questions as well, and sharing an answer would hand one file's verdict to
    # another.
    assert scan_cache_key(file_content, file_info, ruleset) != scan_cache_key(
        file_content, file_info_for(b"zz"), ruleset
    )


@pytest.mark.parametrize(
    "content, matches",
    [
        (b"nothing here but prose", []),
        (b"a line holding LOOM_YARA_FIXTURE in it", ["Loom_Fixture_Marker"]),
        # Binary, and matched on the magic header at offset 0 - the case scanning
        # Tika's extracted text could never make.
        (b"MZ\x90\x00\x03\x00\x00\x00", ["Loom_Fixture_MZ_Header"]),
    ],
)
def test_scan_reports_the_rules_that_matched(
    content: bytes,
    matches: list[str],
    ruleset: Ruleset,
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    assert (
        scan_file_content(
            lazybytes_service_inmemory.from_bytes(content),
            file_info_for(content),
            ruleset,
        )
        == matches
    )


def test_a_scan_that_times_out_reports_not_scanned(
    rules_dir: Path, lazybytes_service_inmemory: InMemoryTempLazyBytesService
):
    # None, not []: nothing was checked against the rules, which is not the same
    # claim as "checked, and nothing matched". A zero timeout makes yara-x abandon
    # every scan, so this does not depend on finding a pathological rule.
    ruleset = compile_ruleset(rules_dir, timeout_seconds=0)
    assert ruleset is not None

    content = b"holding LOOM_YARA_FIXTURE"

    assert (
        scan(
            lazybytes_service_inmemory.from_bytes(content),
            file_info_for(content),
            ruleset,
            is_last_attempt=False,
        )
        is None
    )


def test_a_failed_scan_is_raised_rather_than_cached(
    rules_dir: Path, lazybytes_service_inmemory: InMemoryTempLazyBytesService
):
    # The failure has to escape `scan_file_content` for `scan` to catch it, because
    # that is what keeps "not scanned" out of the cache - cached, it would be handed
    # back for every copy of the bytes and re-indexing could not clear it.
    ruleset = compile_ruleset(rules_dir, timeout_seconds=0)
    assert ruleset is not None

    content = b"holding LOOM_YARA_FIXTURE"

    with pytest.raises(yara_x.TimeoutError):
        scan_file_content(
            lazybytes_service_inmemory.from_bytes(content),
            file_info_for(content),
            ruleset,
        )


def a_file_of(size: int) -> File:
    return File(
        full_name=FilePurePath("sample.bin"),
        source="api-upload",
        sha256="abc123",
        size=size,
    )


def test_a_file_at_the_size_cap_is_still_scanned(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    file_content = lazybytes_service_inmemory.from_bytes(b"")
    file = a_file_of(size=42)

    leg = scan_signature(file_content, file, max_file_size_bytes=42)

    assert leg == chain(
        yara_scan_task.s(file_content, YaraFileInfo.from_file(file)),
        persist_yara_tags_task.s(file.id_),
    )


def test_a_file_above_the_size_cap_is_not_scanned(
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    # The guard against fetching an arbitrarily large file onto a worker's disk.
    file_content = lazybytes_service_inmemory.from_bytes(b"")

    leg = scan_signature(file_content, a_file_of(size=43), max_file_size_bytes=42)

    assert leg == noop.s()


def test_the_skip_flag_drops_the_scan_leg(
    worker_settings: Settings,
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    # Switching the scan off has to leave the chain the same shape, so the group it
    # sits in still completes.
    worker_settings.skip_yara_scan_while_indexing = True

    leg = signature(lazybytes_service_inmemory.from_bytes(b""), a_file_of(size=1))

    assert leg == noop.s()


def test_the_scan_task_reports_not_scanned_without_a_rule_set(
    worker_settings: Settings,
    tmp_path: Path,
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    # Pointed at a directory that does not exist, because the default is the path the
    # chart mounts the rules ConfigMap at - left alone, this would assert that the
    # machine running pytest happens not to have one.
    worker_settings.yara_rules_directory = tmp_path / "absent"
    content = b"holding LOOM_YARA_FIXTURE"

    assert (
        yara_scan_task(
            bound_task(),
            lazybytes_service_inmemory.from_bytes(content),
            file_info_for(content),
        )
        is None
    )


def test_the_scan_task_re_asserts_the_size_cap(
    worker_settings: Settings,
    rules_dir: Path,
    lazybytes_service_inmemory: InMemoryTempLazyBytesService,
):
    # A replayed message was built under whatever the cap was then, so the executing
    # worker decides again before it fetches the bytes.
    content = b"holding LOOM_YARA_FIXTURE"
    worker_settings.yara_rules_directory = rules_dir
    worker_settings.yara_scan_max_file_size_bytes = len(content) - 1

    assert (
        yara_scan_task(
            bound_task(),
            lazybytes_service_inmemory.from_bytes(content),
            file_info_for(content),
        )
        is None
    )
