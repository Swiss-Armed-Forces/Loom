import argparse
import sys
from pathlib import Path
from sqlite3 import Connection

from ._color import print_error
from ._constants import FILES_INDEX
from ._db import _resolve_and_load


def cmd_translate(
    args: argparse.Namespace,
    *,
    db: Connection,
    index_dir: Path = FILES_INDEX,
    cwd: str | None = None,
) -> None:
    resolved = _resolve_and_load(args.name, db=db, index_dir=index_dir, cwd=cwd)
    translation: dict[str, object] | None = resolved.meta.get("translation")

    if not translation:
        print_error("No translation available for this file.")
        sys.exit(1)

    print(translation.get("text") or "")
