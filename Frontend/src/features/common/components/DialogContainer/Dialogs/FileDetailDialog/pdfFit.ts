/**
 * Whether the viewer should be fitted to the width of its container.
 *
 * Fitting asks pdf.js to divide the container's width by the page's, and a
 * container with no layout box makes that zero. pdf.js takes the zero without
 * clamping it, leaves its own scale at the sentinel it uses for "unknown" —
 * which is also zero — and returns early, so the scale is never set at all.
 * Nothing on screen says so: the pages are laid out from a getter that reports
 * an unset scale as 100%, so the document looks right. The first zoom then
 * multiplies the zero and clamps to the minimum, and the page collapses from
 * full width to a tenth of it in one notch.
 *
 * A panel that is hidden while its PDF loads is exactly that case — opening a
 * file in a background tab, or reloading with more than one tab open, or
 * clicking away before the render finishes. So the fit waits for a container
 * with a width, and is taken again when one appears.
 *
 * Once fitted, a later resize must not re-fit: the scale on screen may be one
 * the reader chose, and re-fitting would throw it away.
 */
export const shouldFitToWidth = (
    containerWidth: number,
    hasFitted: boolean,
): boolean => containerWidth > 0 && !hasFitted;

/**
 * The smallest scale a width fit may land on and still show readable text. Below
 * about a fifth, 10pt body text renders under two pixels tall.
 */
export const MIN_FIT_TO_WIDTH_SCALE = 0.2;

/**
 * The scale value to hand pdf.js once a document is laid out.
 *
 * A spreadsheet is rendered as one page per sheet, so its page is as wide as the
 * widest row rather than as wide as a sheet of paper — several thousand points
 * against a panel of a few hundred. pdf.js divides the two with no lower clamp, so
 * fitting such a page to the container's width shrinks it to a grey smear and leaves
 * the reader zooming in by hand on every single file. Past that point the page is
 * shown at its own size instead, which is readable and pans with the middle mouse
 * button like any other oversized document.
 *
 * A page width of zero means the page size is not known yet; fitting to width is the
 * right default for everything else.
 */
export const fitScaleValue = (
    containerWidth: number,
    pageWidth: number,
): "page-width" | "page-actual" =>
    pageWidth > 0 && containerWidth / pageWidth < MIN_FIT_TO_WIDTH_SCALE
        ? "page-actual"
        : "page-width";

/** The scale a sidebar page thumbnail is rendered at when nothing bounds it. */
export const PAGE_THUMBNAIL_SCALE = 0.15;

/** The largest a sidebar page thumbnail's canvas may get on either side. */
export const PAGE_THUMBNAIL_MAX_PX = 400;

/**
 * The scale to render a sidebar page thumbnail of the given page at.
 *
 * The canvas is sized from the viewport, and a browser refuses one past a few
 * thousand pixels a side — which a single-sheet spreadsheet page reaches at the
 * fixed scale alone. Bounding both sides keeps every page renderable; the sidebar
 * displays the canvas at its own width regardless.
 */
export const pageThumbnailScale = (
    pageWidth: number,
    pageHeight: number,
): number =>
    Math.min(
        PAGE_THUMBNAIL_SCALE,
        ...[pageWidth, pageHeight]
            .filter((side) => side > 0)
            .map((side) => PAGE_THUMBNAIL_MAX_PX / side),
    );
