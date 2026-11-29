import re
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formatdate
from typing import NamedTuple
from uuid import UUID

import pytest
import requests

from utils.consts import FILES_ENDPOINT, REQUEST_TIMEOUT
from utils.fetch_from_api import get_file_by_name
from utils.upload_asset import upload_asset, upload_bytes_asset

# test_email_nested_with_long_filename waits for an idle worker, and beat traffic keeps
# is_idle() false for as long as it runs.
pytestmark = pytest.mark.usefixtures("disable_periodic_tasks")

# sova
# basic_email.eml is rendered by renderer_test.py's class corpus; this is the
# only test that puts a non-ASCII email through the chain.
UNICODE_EMAIL_ASSET_NAME = "unicode_email.eml"
# The asset carries this run in its RFC 2047 encoded-word Subject and again in
# its 8bit utf-8 body part, so one string covers both decodes. The trailing
# codepoint is outside the BMP, which is where a charset round-trip breaks
# first. `raw` is a dump of the indexed document including tika_meta, so that is
# where the decoded headers land; `content` is the extracted body.
UNICODE_EMAIL_RUN = "Ξξêë💩"

A4_HEIGHT_POINTS = 841.89
MEDIABOX_PATTERN = re.compile(rb"/MediaBox\s*\[([^\]]*)\]")


class PdfGeometry(NamedTuple):
    page_count: int
    first_page_height_points: float


def read_pdf_geometry(pdf: bytes) -> PdfGeometry:
    """Read page count and first page height from a PDF's uncompressed page boxes."""
    boxes = MEDIABOX_PATTERN.findall(pdf)
    assert boxes, "no /MediaBox found, this does not look like a PDF"
    bottom, top = (float(value) for value in boxes[0].split()[1::2])
    return PdfGeometry(page_count=len(boxes), first_page_height_points=top - bottom)


def fetch_rendered_file(file_id: UUID, rendered_id: str) -> bytes:
    response = requests.get(
        f"{FILES_ENDPOINT}/{file_id}/rendered/{rendered_id}",
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    return response.content


def create_nested_eml(filenames, depth=0):
    """Recursively create nested EML structure."""
    msg = MIMEMultipart()
    msg["Subject"] = f"Email Level {depth}"
    msg["From"] = f"sender{depth}@example.com"
    msg["To"] = f"recipient{depth}@example.com"
    msg["Date"] = formatdate(localtime=True)

    msg.attach(MIMEText(f"This is email at nesting level {depth}.", "plain", "utf-8"))

    if depth < len(filenames):
        # Create nested email
        nested_content = create_nested_eml(filenames, depth + 1)

        attachment = MIMEBase("message", "rfc822")
        attachment.set_payload(nested_content.as_bytes())
        encoders.encode_base64(attachment)
        attachment.add_header(
            "Content-Disposition",
            "attachment",
            filename=("utf-8", "", filenames[depth]),
        )
        msg.attach(attachment)

    return msg


def test_unicode_email_rendered_after_indexing():
    """Non-ASCII headers and body survive indexing and the chromium render."""
    upload_asset(UNICODE_EMAIL_ASSET_NAME)

    indexed_email = get_file_by_name(UNICODE_EMAIL_ASSET_NAME)
    assert UNICODE_EMAIL_RUN in indexed_email.raw
    assert UNICODE_EMAIL_RUN in indexed_email.content
    assert indexed_email.rendered_file.browser_pdf_file_id is not None


def test_email_nested_with_long_filename():
    """A 100-codepoint emoji filename survives nesting and still renders."""
    nested_filenames = ["💩" * 100 + ".eml", "attachment.eml"]
    eml_name = "has_nested.eml"
    eml = create_nested_eml(nested_filenames)

    upload_bytes_asset(
        eml.as_bytes(), upload_file_name=eml_name, additional_recursion_depth=2
    )

    for name in [eml_name] + nested_filenames:
        indexed_email = get_file_by_name(name, wait_for_celery_idle=True)
        assert indexed_email.rendered_file.browser_pdf_file_id is not None


def test_long_email_renders_as_one_continuous_page():
    """An email has no natural page breaks, so its preview is a single tall page."""
    eml_name = "long_email.eml"
    body = "".join(
        f"<p>Paragraph {index}: the quick brown fox jumps over the lazy dog.</p>"
        for index in range(400)
    )
    msg = MIMEText(f"<html><body>{body}</body></html>", "html", "utf-8")
    msg["Subject"] = "A very long email"
    msg["From"] = "sender@example.com"
    msg["To"] = "recipient@example.com"
    msg["Date"] = formatdate(localtime=True)

    upload_bytes_asset(msg.as_bytes(), upload_file_name=eml_name)

    indexed_email = get_file_by_name(eml_name, wait_for_celery_idle=True)
    rendered_id = indexed_email.rendered_file.browser_pdf_file_id
    assert rendered_id is not None
    # The chromium render is the only preview an email gets: LibreOffice would
    # scale it down to fit its own maximum page size, and an image of it adds
    # nothing the PDF does not already show.
    assert indexed_email.rendered_file.office_pdf_file_id is None
    assert indexed_email.rendered_file.image_file_id is None

    geometry = read_pdf_geometry(
        fetch_rendered_file(indexed_email.file_id, rendered_id)
    )
    assert geometry.page_count == 1
    assert geometry.first_page_height_points > A4_HEIGHT_POINTS
