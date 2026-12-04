"""A PEP 503 simple repository serving the generated Python client.

A Loom deployment is the only package index its users are guaranteed to be able to
reach: an air-gapped appliance has no route to PyPI, so a client published only to a
package index is a client nobody on that box can install. The API image's build puts the
client's wheel and the wheels of everything it imports in the wheelhouse this serves, so
an install pointed here with pip's --index-url resolves against the deployment alone.
Documentation/python-client.md has the commands.

That is the whole install interface. A short path redirecting to the wheel would install
the client and then resolve its dependencies from PyPI, which is the one thing the
machines this exists for cannot do, so there is no second way in.
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from functools import lru_cache
from html import escape
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse, HTMLResponse

logger = logging.getLogger(__name__)
router = APIRouter()

# `backend/api/wheelhouse`, which the image build fills with the wheels served here:
# the generated Python client and everything it imports. This is the image's layout
# rather than a setting -- outside a container the directory does not exist, and a
# deployment has nowhere else to put it.
WHEELHOUSE_PATH = Path(__file__).parent.parent.parent / "wheelhouse"

# PEP 503: a name is normalized by lowercasing it and collapsing every run of
# `-`, `_` and `.` into a single `-`.
_NAME_SEPARATOR_RUN = re.compile(r"[-_.]+")


@dataclass(frozen=True)
class Distribution:
    """A wheel in the wheelhouse, under the project name pip asks for it by."""

    project: str
    filename: str
    path: Path


def normalize_project_name(name: str) -> str:
    return _NAME_SEPARATOR_RUN.sub("-", name).lower()


# The provider is here rather than in `api/dependencies.py`, which holds the services
# `init()` constructs and `mock_init()` replaces. A directory the image build wrote
# has nothing to construct and no lifecycle, and it belongs beside the constant that
# names it.
def get_wheelhouse_path() -> Path:
    return WHEELHOUSE_PATH


default_wheelhouse = Depends(get_wheelhouse_path)


def read_wheelhouse(wheelhouse: Path) -> list[Distribution]:
    """Every wheel in the wheelhouse, each tagged with the project it belongs to.

    A missing or unreadable wheelhouse is an empty index rather than an error: the
    directory is written by the image build, and outside a container there is nothing
    to serve. `log_wheelhouse_state` reports the absence once, because at the HTTP
    layer it is indistinguishable from a package nobody asked for.
    """
    try:
        paths = sorted(wheelhouse.glob("*.whl"))
    except OSError:
        logger.debug("Cannot list %s", wheelhouse, exc_info=True)
        return []

    distributions: list[Distribution] = []
    for path in paths:
        # A wheel file name is `{distribution}-{version}(-{build})?-{tags}.whl`, so
        # the distribution is everything up to the first hyphen.
        distribution, _, remainder = path.name.partition("-")
        if not remainder:
            logger.debug("Ignoring %s: not a wheel file name", path.name)
            continue
        distributions.append(
            Distribution(
                project=normalize_project_name(distribution),
                filename=path.name,
                path=path,
            )
        )
    return distributions


def log_wheelhouse_state(wheelhouse: Path = WHEELHOUSE_PATH) -> None:
    """Report what /simple will serve, once, while the app starts.

    An empty index answers every request successfully -- `/simple` is a 200 with no
    anchors and a project is a 404 -- so a wheelhouse the image build failed to write
    reaches a user as pip's "no matching distribution found" and fails no probe.
    """
    if not wheelhouse.is_dir():
        logger.warning(
            "No python client wheelhouse at %s: /simple serves nothing", wheelhouse
        )
        return
    logger.info(
        "Serving %d wheels from %s on /simple",
        len(read_wheelhouse(wheelhouse)),
        wheelhouse,
    )


@lru_cache(maxsize=256)
def _digest(path: str, _mtime_ns: int, _size: int) -> str:
    """The wheel's sha256, memoised on its identity.

    The wheelhouse is written by the image build and does not change for the life of
    the pod, so hashing a wheel a second time answers a question already answered.
    The modification time and size are part of the key rather than inputs: a file
    that changed underneath is a different entry, not the same one again.

    Hashed incrementally, because a wheel is megabytes and the whole of one has no
    reason to be in memory at once.
    """
    with open(path, "rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def digest_of(path: Path) -> str:
    stat = path.stat()
    return _digest(str(path), stat.st_mtime_ns, stat.st_size)


def _index_page(title: str, anchors: list[str]) -> HTMLResponse:
    body = "\n".join(f"    {anchor}<br/>" for anchor in anchors)
    return HTMLResponse(
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "  <head>\n"
        '    <meta name="pypi:repository-version" content="1.0"/>\n'
        f"    <title>{escape(title)}</title>\n"
        "  </head>\n"
        "  <body>\n"
        f"{body}\n"
        "  </body>\n"
        "</html>\n"
    )


# The handlers below are plain `def`, so Starlette runs them in the threadpool rather
# than on the event loop. They stat, read and hash files, and a loop that blocks on a
# multi-megabyte wheel blocks every search request and websocket frame with it.
@router.get("/", include_in_schema=False)
def project_index(
    wheelhouse: Path = default_wheelhouse,
) -> HTMLResponse:
    projects = sorted({d.project for d in read_wheelhouse(wheelhouse)})
    return _index_page(
        "Loom python packages",
        [f'<a href="{escape(project)}/">{escape(project)}</a>' for project in projects],
    )


@router.get("/{project}/", include_in_schema=False)
def distribution_index(
    project: str,
    wheelhouse: Path = default_wheelhouse,
) -> HTMLResponse:
    normalized = normalize_project_name(project)
    distributions = [d for d in read_wheelhouse(wheelhouse) if d.project == normalized]
    if not distributions:
        raise HTTPException(status_code=404, detail=f"No such project: {project}")

    anchors = []
    for distribution in distributions:
        # One unreadable wheel omits itself rather than failing the page: pip reports
        # a 500 as an opaque server error, while a missing anchor is a package it can
        # name.
        try:
            digest = digest_of(distribution.path)
        except OSError:
            logger.error(
                "Cannot read %s, omitting it from the index of %s",
                distribution.path,
                normalized,
            )
            continue
        name = escape(distribution.filename)
        anchors.append(f'<a href="{name}#sha256={digest}">{name}</a>')
    return _index_page(normalized, anchors)


@router.get("/{project}/{filename}", include_in_schema=False)
def download_distribution(
    project: str,
    filename: str,
    wheelhouse: Path = default_wheelhouse,
) -> FileResponse:
    # Matched against the listing rather than joined onto the wheelhouse path, so a
    # traversing file name reaches no file at all.
    normalized = normalize_project_name(project)
    for distribution in read_wheelhouse(wheelhouse):
        if distribution.project == normalized and distribution.filename == filename:
            return FileResponse(
                distribution.path,
                media_type="application/octet-stream",
                filename=filename,
            )
    raise HTTPException(status_code=404, detail=f"No such distribution: {filename}")
