"""Assert every `[tool.docformatter] exclude` entry in the root pyproject is earned.

An entry there names a file docformatter corrupts rather than formats, and nothing else
notices when that stops being true: the hook skips the file forever and the exclusion
outlives the bug it stands for. So each entry is checked against the pinned
docformatter, on a copy, with the repository's own configuration.
"""

import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PYPROJECT = REPO_ROOT / "pyproject.toml"

EXCLUDES: list[str] = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"][
    "docformatter"
]["exclude"]


def docformatter_version() -> str:
    """Name the docformatter a verdict here was reached with."""
    result = subprocess.run(
        [sys.executable, "-m", "docformatter", "--version"],
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.strip() or result.stderr.strip()


def tracked_matches(pattern: str) -> list[Path]:
    """Resolve an exclude entry to the tracked files docformatter matches it against."""
    listing = subprocess.run(
        ["git", "ls-files", "--", "*.py"],
        cwd=REPO_ROOT,
        capture_output=True,
        check=True,
        text=True,
    )
    return [
        REPO_ROOT / line
        for line in listing.stdout.splitlines()
        if line.endswith(pattern)
    ]


def is_rewritten(source: Path, workdir: Path) -> bool:
    """Report whether docformatter changes `source` once the exclusion is bypassed.

    The copy is given a name no exclude entry matches, which is what gets it formatted
    at all. `in-place` in the configuration then writes the copy, and only the copy.
    """
    copy = workdir / "not_excluded.py"
    shutil.copyfile(source, copy)
    before = copy.read_bytes()
    subprocess.run(
        [sys.executable, "-m", "docformatter", "--config", str(PYPROJECT), str(copy)],
        cwd=workdir,
        capture_output=True,
        check=False,
    )
    return copy.read_bytes() != before


@pytest.mark.parametrize("pattern", EXCLUDES)
def test_exclude_is_still_needed(pattern: str, tmp_path: Path) -> None:
    """A file docformatter leaves alone belongs back in the formatted set."""
    matches = tracked_matches(pattern)
    assert matches, f"exclude entry {pattern!r} matches no tracked Python file"

    untouched = [path for path in matches if not is_rewritten(path, tmp_path)]
    assert not untouched, (
        f"{docformatter_version()} no longer rewrites "
        f"{', '.join(str(path.relative_to(REPO_ROOT)) for path in untouched)}; "
        f"drop {pattern!r} from the exclude list in pyproject.toml"
    )
