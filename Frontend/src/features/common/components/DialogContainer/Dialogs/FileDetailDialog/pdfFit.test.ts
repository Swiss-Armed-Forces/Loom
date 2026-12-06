import { describe, expect, it } from "vitest";

import {
    PAGE_THUMBNAIL_MAX_PX,
    PAGE_THUMBNAIL_SCALE,
    fitScaleValue,
    pageThumbnailScale,
    shouldFitToWidth,
} from "./pdfFit";

describe("shouldFitToWidth", () => {
    it("does not fit a container that has no width yet", () => {
        // The case that strands pdf.js at an unset scale, which the first
        // zoom then multiplies and clamps to the minimum.
        expect(shouldFitToWidth(0, false)).toBe(false);
    });

    it("fits once the container has a width", () => {
        expect(shouldFitToWidth(1200, false)).toBe(true);
    });

    it("leaves a document that has been fitted alone", () => {
        // A resize must not take back a zoom the reader chose.
        expect(shouldFitToWidth(1200, true)).toBe(false);
    });
});

describe("fitScaleValue", () => {
    it("fits an ordinary page to the width of its container", () => {
        // A4 at 72dpi in a panel of 800px: a scale around 1.3.
        expect(fitScaleValue(800, 595)).toBe("page-width");
    });

    it("shows a page too wide to fit readably at its own size", () => {
        // A workbook rendered as one page per sheet: fitting that to 800px would
        // land around 0.07, which renders body text sub-pixel.
        expect(fitScaleValue(800, 11000)).toBe("page-actual");
    });

    it("fits to width while the page size is still unknown", () => {
        expect(fitScaleValue(800, 0)).toBe("page-width");
    });
});

describe("pageThumbnailScale", () => {
    it("leaves an ordinary page at the fixed scale", () => {
        expect(pageThumbnailScale(595, 842)).toBe(PAGE_THUMBNAIL_SCALE);
    });

    it("bounds a page wide enough to exceed the canvas limits", () => {
        const scale = pageThumbnailScale(11000, 2000);
        expect(11000 * scale).toBeLessThanOrEqual(PAGE_THUMBNAIL_MAX_PX);
        expect(2000 * scale).toBeLessThanOrEqual(PAGE_THUMBNAIL_MAX_PX);
    });

    it("bounds a page that is tall rather than wide", () => {
        const scale = pageThumbnailScale(600, 90000);
        expect(90000 * scale).toBeLessThanOrEqual(PAGE_THUMBNAIL_MAX_PX);
    });
});
