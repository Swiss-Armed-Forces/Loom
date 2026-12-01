"""Unit tests for cicd/check_markers.sh.

A marker check that stops matching fails open: the hook stays green while the
tree it keeps clean fills up unnoticed. So each shape it claims to catch is
planted here, along with the cases it has to let through — a one-word label
naming what it sits on, a markdown heading, a fixture written in another
script.

The script resolves the repository from its own location and reads it with
`git grep`, so a case is a scratch git repository with the script copied into
the `cicd/` directory it expects.

The characters under test are written as escapes: spelled literally they would
be markers in this file, and the checker reads its own tree.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
CHECKER = REPO_ROOT / "cicd" / "check_markers.sh"

ZERO_WIDTH_SPACE = "\u200b"
CYRILLIC_SMALL_A = "\u0430"


@pytest.fixture(name="tree")
def tree_fixture(tmp_path: Path) -> Path:
    """A git repository carrying the checker and nothing else."""
    (tmp_path / "cicd").mkdir()
    shutil.copy(CHECKER, tmp_path / "cicd" / "check_markers.sh")
    subprocess.run(["git", "init", "--quiet"], cwd=tmp_path, check=True)
    return tmp_path


def run(tree: Path, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Write the files, track them and report what the checker says."""
    for name, body in files.items():
        (tree / name).write_text(body, encoding="utf-8")
    subprocess.run(["git", "add", "--all"], cwd=tree, check=True)
    return subprocess.run(
        [str(tree / "cicd" / "check_markers.sh")],
        cwd=tree,
        capture_output=True,
        check=False,
        text=True,
    )


def test_a_tree_without_markers_passes(tree: Path) -> None:
    """The checker is itself in the tree it reads, so this covers it too."""
    result = run(
        tree,
        {
            "module.py": (
                "# The broker clamps a value outside the range.\nPRIORITY = 3\n"
            ),
            "widget.ts": "// How much lies outside the visible part.\nconst x = 1;\n",
        },
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("module.py", "# nondescript\nPRIORITY = 3\n"),
        ("widget.ts", "// nondescript\nconst x = 1;\n"),
        ("guide.md", "# Title\n\n<!-- nondescript -->\n\nProse.\n"),
    ],
)
def test_a_lone_token_comment_is_caught(tree: Path, name: str, body: str) -> None:
    """One bare word on its own is the shape every marker family has taken."""
    result = run(tree, {name: body})
    assert result.returncode == 1
    assert "one bare word" in result.stderr
    assert name in result.stderr


def test_a_one_word_label_the_tree_uses_passes(tree: Path) -> None:
    """A word naming what the lines below it install is not a marker."""
    result = run(tree, {"Dockerfile": "# bash\nRUN apk add bash\n"})
    assert result.returncode == 0, result.stderr


def test_a_markdown_heading_is_not_read_as_a_comment(tree: Path) -> None:
    """`# word` in markdown is a heading, which is why hashes are not read there."""
    result = run(tree, {"guide.md": "# nondescript\n\nA page titled in one word.\n"})
    assert result.returncode == 0, result.stderr


def test_an_invisible_character_is_caught(tree: Path) -> None:
    """A zero-width space inside a string reads as nothing at all."""
    result = run(tree, {"module.py": f'NAME = "pass{ZERO_WIDTH_SPACE}age"\n'})
    assert result.returncode == 1
    assert "invisible character" in result.stderr


def test_a_homoglyph_inside_a_latin_word_is_caught(tree: Path) -> None:
    """A Cyrillic letter standing in for a Latin one reads as the Latin word."""
    result = run(tree, {"module.py": f'NAME = "p{CYRILLIC_SMALL_A}ssage"\n'})
    assert result.returncode == 1
    assert "mixes Latin" in result.stderr


def test_a_fixture_written_wholly_in_another_script_passes(tree: Path) -> None:
    """Non-Latin test data is a word in one script, not a substituted letter."""
    body = f'NAME = "{CYRILLIC_SMALL_A * 4}"\n'
    result = run(tree, {"module.py": body})
    assert result.returncode == 0, result.stderr
