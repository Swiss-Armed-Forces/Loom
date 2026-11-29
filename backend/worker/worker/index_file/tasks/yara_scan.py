import hashlib
import importlib.metadata
import logging
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import yara_x
from celery import chain, signals
from celery.canvas import Signature
from common.dependencies import get_celery_app, get_lazybytes_service
from common.file.file_repository import File, YaraTag
from common.services.lazybytes_service import TempLazyBytes
from common.settings import WorkerType
from common.utils.cache import cache
from pydantic import BaseModel

from worker.index_file.infra.file_indexing_task import FileIndexingTask
from worker.index_file.infra.indexing_persister import IndexingPersister
from worker.settings import settings
from worker.utils.persisting_task import persisting_task

logger = logging.getLogger(__name__)

app = get_celery_app()

# marrowind
RULE_FILE_SUFFIXES = (".yar", ".yara")

# Where a pattern stops recording matches. Only the rule names are ever read, while
# the scanner keeps an offset and a length per match of every pattern: a repetitive
# file near the size cap against a short pattern otherwise accumulates millions of
# those records in the worker's cgroup to produce a list of strings. The cap is not
# semantically free - a count-based condition is decided on what was recorded, so
# `#a > N` never fires for an N at or above it - but at this height only a rule
# counting into the thousands notices, and such a rule is vanishingly rare.
MAX_MATCHES_PER_PATTERN = 1_000

# yara-x decides from each rule's condition whether match positions have to be tracked
# at all, and skips the tracking for the conditions that do not need it. Only rule
# names are read here, so the bookkeeping the flag drops is bookkeeping nothing looks
# at: it is both faster and less lossy than the recording cap, which decides blindly.
# The cap stays as the bound for the rules that genuinely do count.
FAST_SCAN = True

# A ScanError is as much a statement about the worker's disk as about the bytes -
# yara-x raises it when it cannot open or map the temporary copy - so it is retried
# before the file is written off as unscannable.
YARA_SCAN_MAX_RETRIES = 5


class Ruleset(NamedTuple):
    """The compiled rules one worker process scans with, and the bounds each scan runs
    under.

    Attributes:
        rules: The compiled rule set.
        fingerprint: Digest over everything that decides what matches - the rule
            sources, the engine that compiled them and the bounds the scan runs
            under. It is part of the scan cache key, so a verdict reached under one
            of those is never handed back under another.
        timeout_seconds: How long one scan may run before it is abandoned.
        max_matches_per_pattern: Where a pattern stops recording matches.
    """

    rules: yara_x.Rules
    fingerprint: str
    timeout_seconds: int
    max_matches_per_pattern: int


class YaraFileInfo(BaseModel):
    """What the scan leg needs off the file: its cache key, its size and a name for the
    log.

    The whole ``File`` would otherwise cross the broker once per indexed file.
    """

    sha256: str
    full_name: str
    size: int

    @staticmethod
    def from_file(file: File) -> "YaraFileInfo":
        return YaraFileInfo(
            sha256=file.sha256, full_name=str(file.full_name), size=file.size
        )


def compile_ruleset(
    directory: Path,
    timeout_seconds: int,
    max_matches_per_pattern: int = MAX_MATCHES_PER_PATTERN,
) -> Ruleset | None:
    """Compile every rule file in ``directory`` into one rule set.

    Returns None when the operator supplied nothing usable - no directory, no rule
    file in it, or no file in it that compiles - which is the normal state of a
    deployment that configures no rules. A file that cannot be read or does not
    compile is named in the log and left out rather than taking the rest of the set
    down with it.
    """
    try:
        paths = sorted(
            path
            for path in directory.iterdir()
            # Case-insensitively: a rule set baked into the worker image comes from
            # wherever the operator got it, and a vendor shipping `.YAR` is dropped
            # silently otherwise. The chart assertion stays strict, because a
            # ConfigMap key is something the operator types.
            if path.suffix.lower() in RULE_FILE_SUFFIXES and path.is_file()
        )
    except FileNotFoundError:
        logger.info(
            "No YARA rules directory at '%s'; files are reported as not scanned",
            directory,
        )
        return None
    except OSError:
        # A directory that is there but cannot be listed - a broken mount, a wrong
        # `yara_rules_directory`, a permission problem on the volume - is a fault
        # rather than the supported "no rules configured" state, and looks exactly
        # like it from the outside.
        logger.warning(
            "The YARA rules directory '%s' cannot be listed; files are reported as"
            " not scanned",
            directory,
            exc_info=True,
        )
        return None

    if not paths:
        logger.info(
            "No YARA rule file in '%s'; files are reported as not scanned", directory
        )
        return None

    # Includes off: an `include` resolves against the worker's working directory, so
    # with them on what compiles is a property of the worker's filesystem rather than
    # of the rules alone, and the included source never reaches the fingerprint below.
    # It costs nothing, because every rule file in the directory is added as a source
    # here whether or not another one includes it. The refused `include` lands in
    # compiler.errors() like any other source error and is logged below, while the
    # file holding it still contributes its own rules.
    #
    # Regular expressions stay strict (`relaxed_re_syntax` off): a construct the
    # original YARA accepts and yara-x does not is named in the log as a source that
    # does not compile, rather than taken under a looser parser into a pattern that
    # may not mean what its author wrote.
    compiler = yara_x.Compiler(includes_enabled=False)
    # An invalid rule is dropped on its own rather than failing the file it sits in.
    # A source that does not parse at all is dropped the same way, and both are in
    # compiler.errors() below.
    compiler.ignore_invalid_rules(True)
    digest = hashlib.sha256()
    # What matches is decided by the engine and by the scan bounds as much as by the
    # sources, and the digest is the half of the scan cache key that has to notice a
    # change in any of them.
    digest.update(importlib.metadata.version("yara-x").encode())
    digest.update(f"{max_matches_per_pattern}:{FAST_SCAN}:".encode())
    for path in paths:
        try:
            # `utf-8-sig` drops a byte-order mark, which vendor and Windows-authored
            # rule files routinely carry and which yara-x rejects as a syntax error
            # at line 1, taking the whole file with it. It is still strict for a file
            # that is not UTF-8 at all: decoded with replacement, a rule file written
            # in latin-1 would compile into patterns over U+FFFD, matching bytes
            # nobody wrote, loading without complaint and never firing.
            source = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError):
            logger.warning(
                "YARA rule file '%s' cannot be read as UTF-8; leaving it out",
                path,
                exc_info=True,
            )
            continue
        compiler.add_source(source, origin=path.name)
        # Length-prefixed over the encoded bytes - the digest consumes bytes, so a
        # count of code points would not frame a non-ASCII name or source - and the
        # framing is what keeps two different rule sets from feeding it the same
        # bytes.
        name_bytes = path.name.encode()
        source_bytes = source.encode()
        digest.update(f"{len(name_bytes)}:".encode() + name_bytes)
        digest.update(f"{len(source_bytes)}:".encode() + source_bytes)

    for error in compiler.errors():
        logger.warning("YARA source does not compile: %s", error.get("text", error))
    for warning in compiler.warnings():
        # A slow pattern is reported here and nowhere else, and against the scan
        # timeout it is the difference between a corpus that is scanned and one
        # reported as not scanned with nothing naming the rule responsible.
        logger.warning(
            "YARA source compiles with a warning: %s", warning.get("text", warning)
        )

    rules = compiler.build()
    if next(iter(rules), None) is None:
        logger.info(
            "No YARA rule in '%s' compiles; files are reported as not scanned",
            directory,
        )
        return None

    return Ruleset(
        rules=rules,
        fingerprint=digest.hexdigest(),
        timeout_seconds=timeout_seconds,
        max_matches_per_pattern=max_matches_per_pattern,
    )


@lru_cache(maxsize=1)
def _configured_ruleset() -> Ruleset | None:
    """The verdict about this worker's configured rules, reached once per process.

    Compiling costs far more than a scan does and the rules are fixed for the lifetime
    of the container - an edited ``pipeline.yara_rules`` rolls the Deployment - so it
    happens once here rather than once per file. Lazily rather than at import, so a
    process that merely imports this module and never scans pays nothing for it.

    Only a verdict is memoised: ``lru_cache`` stores nothing for a call that raised, so
    a compile that failed on a transient - a projection swapped underneath it, a
    directory briefly unreadable - is retried on the next file instead of pinning the
    process to "not scanned" for its whole lifetime.
    """
    return compile_ruleset(
        settings.yara_rules_directory, settings.yara_scan_timeout_seconds
    )


def get_ruleset() -> Ruleset | None:
    """The rule set this worker process scans with.

    A guard as broad as the rule sources are arbitrary: what a compiler can be handed
    is whatever the operator put in the ConfigMap, and a file reported as not scanned
    is a better outcome than a scan leg that fails the chain.

    ``BaseException`` rather than ``Exception`` because the compiler is a Rust
    extension and a pyo3 panic arrives as a ``BaseException``. ``signature()`` calls
    this while the indexing chain is still being built, so anything escaping here
    fails ``index_file_task`` before the group exists and leaves the file unindexed
    altogether rather than merely unscanned.

    The two ways the worker itself is asked to stop are excluded from the guard: a
    pool shutdown and a terminated task reach a task as ``BaseException`` subclasses,
    and a swallowed one leaves the process carrying on as if nothing had been asked
    of it.
    """
    try:
        return _configured_ruleset()
    except BaseException as exc:  # pylint: disable=broad-exception-caught
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        logger.warning(
            "The YARA rules in '%s' cannot be compiled; files are reported as not"
            " scanned",
            settings.yara_rules_directory,
            exc_info=True,
        )
        return None


@signals.worker_init.connect
def compile_the_rules_before_the_pool_forks(*_, **__) -> None:
    """Reach the rule set once in the worker's parent process.

    A prefork child inherits the compiled set by copy-on-write, so one compile serves
    the whole pod rather than one per child against its memory limit - a published
    rule set is hundreds of MiB. It also puts a rule set that does not compile in the
    log at pod start rather than on the first indexed file.

    Only the worker types that run the scan task: the persister and the beat would
    hold a rule set they never read.
    """
    if settings.worker_type in (WorkerType.WORKER, WorkerType.REAPER):
        get_ruleset()


def signature(file_content: TempLazyBytes, file: File) -> Signature:
    """Create the signature for the chain that scans the file's original bytes with the
    configured YARA rules and persists the names of the rules that matched."""
    if settings.skip_yara_scan_while_indexing:
        return noop.s()
    return scan_signature(file_content, file, settings.yara_scan_max_file_size_bytes)


def scan_signature(
    file_content: TempLazyBytes,
    file: File,
    max_file_size_bytes: int,
) -> Signature:
    """The scan leg for one file, or ``noop`` where the file is too large to scan.

    Whether there are rules at all is left to ``yara_scan_task``, which is the process
    that would do the scanning: deciding it here would compile the rule set in every
    process that dispatches an index, and during a rules rollout would let a dispatcher
    with no rules suppress a leg the pod running it could have carried out.

    The bound is an argument rather than a read of ``settings``, so what this decides is
    exercised by handing it the two states that matter.
    """
    # The scan fetches the original bytes and writes them to the worker's disk, which
    # the scan timeout does not bound - it covers the scan itself. Deciding here keeps
    # an outsized file from being transferred at all.
    if file.size > max_file_size_bytes:
        logger.info(
            "'%s' is larger than %s bytes; reporting it as not scanned by YARA",
            file.full_name,
            max_file_size_bytes,
        )
        return noop.s()

    return chain(
        yara_scan_task.s(file_content, YaraFileInfo.from_file(file)),
        persist_yara_tags_task.s(file.id_),
    )


@app.task(base=FileIndexingTask)
def noop(*_, **__):
    pass


@app.task(  # type: ignore[call-overload]
    base=FileIndexingTask,
    bind=True,
    autoretry_for=(yara_x.ScanError,),
    max_retries=YARA_SCAN_MAX_RETRIES,
    retry_backoff=True,
)
def yara_scan_task(
    self: FileIndexingTask, file_content: TempLazyBytes, file_info: YaraFileInfo
) -> list[YaraTag] | None:
    """Return the names of the rules the file's bytes match.

    None, not [] - an empty list says "scanned, and nothing matched", which is a
    claim about the corpus that a file nothing could scan does not support.
    persist_yara_tags_task skips persisting on None.
    """
    ruleset = get_ruleset()
    if ruleset is None:
        # At the level the size cap below uses, not at warning: having no rules is a
        # configured state rather than a failure, and `get_ruleset` already names the
        # fault at warning where there is one. Without a line here the file carries no
        # trace of the decision at all - `yara_tags` is left unset.
        logger.info(
            "No YARA rule set in this worker; reporting '%s' as not scanned",
            file_info.full_name,
        )
        return None

    # Asserted again rather than trusted from the dispatch: the reaper replays
    # dead-lettered messages, so a message built under a higher
    # `yara_scan_max_file_size_bytes` would otherwise still fetch its file and write a
    # full copy of it to the worker's disk.
    if file_info.size > settings.yara_scan_max_file_size_bytes:
        logger.info(
            "'%s' is larger than %s bytes; reporting it as not scanned by YARA",
            file_info.full_name,
            settings.yara_scan_max_file_size_bytes,
        )
        return None

    return scan(file_content, file_info, ruleset, self.is_last_attempt)


def scan(
    file_content: TempLazyBytes,
    file_info: YaraFileInfo,
    ruleset: Ruleset,
    is_last_attempt: bool,
) -> list[YaraTag] | None:
    """The rules that matched, or None when the scan reached no verdict.

    A scan that fails is handled here rather than inside ``scan_file_content`` so that
    only a verdict is ever cached. Cached, "not scanned" would be handed back for
    every copy of the same bytes until the entry expired, and re-indexing the file
    would not clear it: the key is the content and the rule set, neither of which the
    failure changed.

    A ``ScanError`` covers the temporary copy the scanner reads as well as the bytes in
    it - a full or failing ``tempfile_dir`` arrives here - so it is re-raised for the
    task to retry until the budget is spent, and only then degrades to "not scanned".
    """
    try:
        return scan_file_content(file_content, file_info, ruleset)
    except yara_x.TimeoutError:
        logger.warning(
            "YARA scan of '%s' ran past %s seconds; reporting it as not scanned",
            file_info.full_name,
            ruleset.timeout_seconds,
        )
        return None
    except yara_x.ScanError:
        if not is_last_attempt:
            # Re-raise the same object: autoretry_for matches on what leaves here.
            raise
        logger.warning(
            "YARA scan of '%s' failed on every attempt; reporting it as not scanned",
            file_info.full_name,
            exc_info=True,
        )
        return None


class ScanCacheKey(NamedTuple):
    """What a cached scan verdict is keyed on.

    A match is a function of the bytes and of the rule set, and the fingerprint covers
    the engine and the scan bounds alongside the sources, so nothing that decides what
    matches is outside this key.

    Attributes:
        sha256: Digest of the bytes that were scanned.
        ruleset_fingerprint: ``Ruleset.fingerprint`` of the rules they were scanned
            against.
    """

    sha256: str
    ruleset_fingerprint: str


def scan_cache_key(
    _file_content: TempLazyBytes, file_info: YaraFileInfo, ruleset: Ruleset
) -> ScanCacheKey:
    return ScanCacheKey(
        sha256=file_info.sha256, ruleset_fingerprint=ruleset.fingerprint
    )


@cache(key_function=scan_cache_key)
def scan_file_content(
    file_content: TempLazyBytes, file_info: YaraFileInfo, ruleset: Ruleset
) -> list[YaraTag]:
    """Scan the file's original bytes and return the rule names that matched.

    Raises ``yara_x.TimeoutError`` when the scan runs past the rule set's bound and
    ``yara_x.ScanError`` when it cannot be carried out at all. Both are verdicts about
    this attempt rather than about the bytes, so neither is cached.
    """
    # Only on a cache miss, so this is one line per set of bytes actually scanned.
    logger.debug(
        "Scanning '%s' against the YARA rules fingerprinted %s",
        file_info.full_name,
        ruleset.fingerprint,
    )
    scanner = yara_x.Scanner(ruleset.rules)
    scanner.set_timeout(ruleset.timeout_seconds)
    scanner.fast_scan(FAST_SCAN)
    scanner.max_matches_per_pattern(ruleset.max_matches_per_pattern)
    with get_lazybytes_service().load_file_named(lazy_bytes=file_content) as fd:
        results = scanner.scan_file(fd.name)
        # Sorted: the scanner's own order is not guaranteed across engine versions or
        # rule-set edits, and this list is both cached and persisted, so two copies of
        # the same bytes have to carry their tags in the same order.
        return sorted(rule.identifier for rule in results.matching_rules)


@persisting_task(app, IndexingPersister)
def persist_yara_tags_task(
    persister: IndexingPersister, yara_tags: list[YaraTag] | None
):
    if yara_tags is None:
        return
    persister.set_yara_tags(yara_tags)
