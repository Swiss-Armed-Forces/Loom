"""Test the render tasks."""

from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from common.file.file_repository import File, FilePurePath
from common.services.lazybytes_service import InMemoryTempLazyBytesService, LazyBytes
from gotenberg_client._libreoffice.routes import SyncOfficeDocumentToPdfRoute
from wand.exceptions import MissingDelegateError, WandException

from worker.dependencies import get_gotenberg_client
from worker.index_file.tasks.render import (
    OFFICE_RENDER_EXTENSIONS,
    SINGLE_PAGE_SHEET_EXTENSIONS,
    RenderFile,
    render_image_png_task,
    render_office_to_pdf_task,
)

# pylint: disable=redefined-outer-name

TEST_ASSETS_DIR = Path(__file__).parent / "assets"

PDF_BYTES = b"%PDF-1.7"


@pytest.fixture
def render_file() -> RenderFile:
    """Provide a sample RenderFile for testing."""
    return RenderFile(
        short_name="test_file", extension=".png", cache_key="test_cache_key"
    )


@pytest.fixture
def gotenberg_route() -> MagicMock:
    """The LibreOffice route the Gotenberg double `mock_init` installed hands out.

    Specced against the real route, so a method this suite asserts on has to be one the
    client actually has -- which is the half of the Gotenberg contract a test can hold
    on to. The form field names on the far side of it are Gotenberg's own.
    """
    route = MagicMock(spec=SyncOfficeDocumentToPdfRoute)
    route.convert.return_value = route
    route.single_page_sheets.return_value = route
    route.run.return_value.content = PDF_BYTES

    client = cast(MagicMock, get_gotenberg_client())
    client.libre_office.to_pdf.return_value.__enter__.return_value = route

    return route


@pytest.fixture
def sample_png_bytes() -> bytes:
    """Provide sample PNG bytes from test assets."""
    png_path = TEST_ASSETS_DIR / "python.png"
    return png_path.read_bytes()


class TestRenderImagePngTask:
    """Test suite for render_image_png_task."""

    def test_returns_none_when_file_content_is_none(
        self, render_file: RenderFile
    ) -> None:
        """Test that None is returned when file_content is None."""
        result = render_image_png_task(None, render_file)
        assert result is None

    def test_creates_rendered_image_for_simple_image(
        self,
        lazybytes_service_inmemory: InMemoryTempLazyBytesService,
        sample_png_bytes: bytes,
        render_file: RenderFile,
    ) -> None:
        """Test successful rendered image creation for a simple image."""
        # Setup
        lazy_bytes = lazybytes_service_inmemory.from_bytes(sample_png_bytes)

        # Execute
        result = render_image_png_task(lazy_bytes, render_file)

        # Assert
        assert result is not None
        assert isinstance(result, LazyBytes)

    def test_returns_lazybytes_from_blob(
        self,
        lazybytes_service_inmemory: InMemoryTempLazyBytesService,
        sample_png_bytes: bytes,
        render_file: RenderFile,
    ) -> None:
        """Test that result is properly converted to LazyBytes."""
        # Setup
        lazy_bytes = lazybytes_service_inmemory.from_bytes(sample_png_bytes)

        # Execute
        result = render_image_png_task(lazy_bytes, render_file)

        # Assert
        assert result is not None
        assert isinstance(result, LazyBytes)

    @pytest.mark.parametrize(
        "exception_class",
        [WandException, MissingDelegateError],
    )
    @patch("worker.index_file.tasks.render.Image")
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def test_returns_none_on_image_exception(
        self,
        mock_image_class: MagicMock,
        exception_class: type[Exception],
        lazybytes_service_inmemory: InMemoryTempLazyBytesService,
        sample_png_bytes: bytes,
        render_file: RenderFile,
    ) -> None:
        """Test that None is returned when Image raises an exception."""
        # Setup
        lazy_bytes = lazybytes_service_inmemory.from_bytes(sample_png_bytes)

        # Mock Image to raise the exception
        mock_image_class.return_value.__enter__.side_effect = exception_class(
            "Test error"
        )

        # Execute
        result = render_image_png_task(lazy_bytes, render_file)

        # Assert
        assert result is None

    @patch("worker.index_file.tasks.render.Image")
    def test_returns_none_when_blob_is_not_bytes(
        self,
        mock_image_class: MagicMock,
        lazybytes_service_inmemory: InMemoryTempLazyBytesService,
        sample_png_bytes: bytes,
        render_file: RenderFile,
    ) -> None:
        """Test that None is returned when make_blob returns non-bytes."""
        # Setup
        lazy_bytes = lazybytes_service_inmemory.from_bytes(sample_png_bytes)

        # Mock Image with non-bytes blob
        mock_image = MagicMock()
        mock_image.width = 500
        mock_image.make_blob.return_value = "not bytes"  # Invalid return type
        mock_image_class.return_value.__enter__.return_value = mock_image
        mock_image_class.return_value.__exit__.return_value = None

        # Execute
        result = render_image_png_task(lazy_bytes, render_file)

        # Assert
        assert result is None

    @patch("worker.index_file.tasks.render.Image")
    def test_returns_none_when_blob_is_none(
        self,
        mock_image_class: MagicMock,
        lazybytes_service_inmemory: InMemoryTempLazyBytesService,
        sample_png_bytes: bytes,
        render_file: RenderFile,
    ) -> None:
        """Test that None is returned when make_blob returns None."""
        # Setup
        lazy_bytes = lazybytes_service_inmemory.from_bytes(sample_png_bytes)

        # Mock Image with None blob
        mock_image = MagicMock()
        mock_image.width = 500
        mock_image.make_blob.return_value = None
        mock_image_class.return_value.__enter__.return_value = mock_image
        mock_image_class.return_value.__exit__.return_value = None

        # Execute
        result = render_image_png_task(lazy_bytes, render_file)

        # Assert
        assert result is None


class TestRenderOfficeToPdfTask:
    """Test suite for render_office_to_pdf_task."""

    def test_single_page_sheet_extensions_are_office_extensions(self) -> None:
        """An extension outside OFFICE_RENDER_EXTENSIONS never reaches the route."""
        assert SINGLE_PAGE_SHEET_EXTENSIONS <= OFFICE_RENDER_EXTENSIONS

    def test_the_cache_key_separates_two_extensions(self) -> None:
        """The same bytes under a tabular and a plain name render differently."""

        def render_file(full_name: str) -> RenderFile:
            return RenderFile.from_file(
                File(
                    full_name=FilePurePath(full_name),
                    source="api-upload",
                    sha256="abc123",
                    size=42,
                )
            )

        assert render_file("data.csv").cache_key != render_file("data.txt").cache_key

    @pytest.mark.parametrize(
        ("extension", "expect_single_page_sheets"),
        [(".xlsx", True), (".csv", True), (".ods", True), (".docx", False)],
    )
    def test_single_page_sheets_only_for_tabular_documents(
        self,
        extension: str,
        expect_single_page_sheets: bool,
        lazybytes_service_inmemory: InMemoryTempLazyBytesService,
        gotenberg_route: MagicMock,
    ) -> None:
        """Test that only tabular documents are rendered one page per sheet."""
        # Setup
        lazy_bytes = lazybytes_service_inmemory.from_bytes(b"document content")
        render_file = RenderFile(
            short_name="document",
            extension=extension,
            cache_key=f"test_cache_key{extension}",
        )

        # Execute
        result = render_office_to_pdf_task(lazy_bytes, render_file)

        # Assert
        assert result is not None
        with lazybytes_service_inmemory.load_memoryview(result) as content:
            assert bytes(content) == PDF_BYTES
        gotenberg_route.convert.assert_called_once()
        if expect_single_page_sheets:
            gotenberg_route.single_page_sheets.assert_called_once_with(
                single_page_sheets=True
            )
        else:
            gotenberg_route.single_page_sheets.assert_not_called()
