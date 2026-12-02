import { describe, expect, it } from "vitest";

import {
    admitForPrefetch,
    LEAD_VIEWPORTS,
    prefetchWindow,
    rowsPerViewport,
    maxSpeculativeInFlight,
    prefetchOrder,
    sampleScrollSpeed,
    SCROLL_IDLE_MS,
    SCROLL_SPEED_SAMPLE_MS,
    scrollSpeedAt,
    scrollViewportsPerSecond,
    THUMBNAIL_NEIGHBOURS,
    thumbnailWarmRange,
    TRAIL_VIEWPORTS,
} from "./resultPrefetch";

const base = {
    range: { startIndex: 50, endIndex: 55 },
    count: 500,
    rowsPerViewport: 4,
    direction: "forward" as const,
    includeLead: true,
};

const LEAD = Math.ceil(LEAD_VIEWPORTS * base.rowsPerViewport);
const TRAIL = Math.ceil(TRAIL_VIEWPORTS * base.rowsPerViewport);

describe("prefetchWindow", () => {
    it("reports nothing before the list has said where it is", () => {
        expect(prefetchWindow({ ...base, range: null })).toBeNull();
    });

    it("reports nothing for an empty list", () => {
        expect(prefetchWindow({ ...base, count: 0 })).toBeNull();
    });

    it("leads ahead and trails behind when scrolling down", () => {
        expect(prefetchWindow(base)).toEqual({
            startIndex: 50 - TRAIL,
            endIndex: 55 + LEAD,
        });
    });

    it("puts the lead above when scrolling up", () => {
        expect(prefetchWindow({ ...base, direction: "backward" })).toEqual({
            startIndex: 50 - LEAD,
            endIndex: 55 + TRAIL,
        });
    });

    // Down is where a list is read, so the first scroll of a session should
    // already be warm ahead of the user rather than behind them.
    it("treats a list that has not moved yet as heading down", () => {
        expect(prefetchWindow({ ...base, direction: null })).toEqual(
            prefetchWindow({ ...base, direction: "forward" }),
        );
    });

    it("narrows to what is on screen when speculation is off", () => {
        expect(prefetchWindow({ ...base, includeLead: false })).toEqual({
            startIndex: 50,
            endIndex: 55,
        });
    });

    describe("the ends of the list", () => {
        it("does not reach above the first row", () => {
            const window = prefetchWindow({
                ...base,
                range: { startIndex: 0, endIndex: 3 },
                direction: "backward",
            });

            expect(window?.startIndex).toBe(0);
        });

        it("does not reach past the last row", () => {
            const window = prefetchWindow({
                ...base,
                range: { startIndex: 495, endIndex: 499 },
            });

            expect(window?.endIndex).toBe(499);
        });
    });

    // A screenful of tall cards is fewer rows than a screenful of short ones,
    // and the lead has to be the same amount of reading either way.
    it("scales the lead with how many rows fit on screen", () => {
        const tight = prefetchWindow({ ...base, rowsPerViewport: 2 });
        const loose = prefetchWindow({ ...base, rowsPerViewport: 8 });

        expect(loose!.endIndex - loose!.startIndex).toBeGreaterThan(
            tight!.endIndex - tight!.startIndex,
        );
    });

    it("still covers the visible rows when a screenful is one row", () => {
        const window = prefetchWindow({ ...base, rowsPerViewport: 0 });

        expect(window!.startIndex).toBeLessThanOrEqual(base.range.startIndex);
        expect(window!.endIndex).toBeGreaterThanOrEqual(base.range.endIndex);
    });
});

describe("rowsPerViewport", () => {
    it("counts how many rows a screenful holds", () => {
        expect(rowsPerViewport(800, 260)).toBe(4);
    });

    it("never reports less than one row", () => {
        expect(rowsPerViewport(100, 4_000)).toBe(1);
        expect(rowsPerViewport(800, 0)).toBe(1);
    });
});

describe("scrollViewportsPerSecond", () => {
    it("measures speed in screenfuls rather than pixels", () => {
        expect(scrollViewportsPerSecond(1_600, 1_000, 800)).toBe(2);
    });

    it("reads a scroll up as just as fast as a scroll down", () => {
        expect(scrollViewportsPerSecond(-1_600, 1_000, 800)).toBe(2);
    });

    // The unit matters: an unhurried read of a dense list is 16 rows a second
    // and a leisurely read of a loose one is 2, but both are well under a
    // screenful. Measuring in rows switches the lead off exactly where the
    // rows are shortest and most of them are needed.
    it("reads the same speed the same however tall the rows are", () => {
        expect(scrollViewportsPerSecond(640, 1_000, 800)).toBe(
            scrollViewportsPerSecond(640, 1_000, 800),
        );
        expect(scrollViewportsPerSecond(640, 1_000, 800)).toBeLessThan(1);
    });

    // Otherwise the first sample of a scroll reads as infinitely fast and
    // suppresses the very speculation it should be starting.
    it("is zero when no time has passed", () => {
        expect(scrollViewportsPerSecond(500, 0, 800)).toBe(0);
    });
});

describe("sampleScrollSpeed", () => {
    const VIEWPORT = 800;
    const reading = { offset: 2_000, at: 1_000, viewportsPerSecond: 0 };
    const scrolledTo = (offset: number, at: number) =>
        sampleScrollSpeed({
            previous: reading,
            offset,
            at,
            isScrolling: true,
            viewportHeight: VIEWPORT,
        });

    // A row settling on its measured height shifts the offset by tens of
    // pixels while nothing moves on screen. Over one frame that reads as
    // several screenfuls a second, which switches the lead off.
    it("keeps the reading in hand through a measurement correction", () => {
        expect(scrolledTo(2_020, 1_016)).toBe(reading);
    });

    it("reads the speed over the stretch once it is long enough", () => {
        expect(scrolledTo(2_240, 1_000 + SCROLL_SPEED_SAMPLE_MS)).toEqual({
            offset: 2_240,
            at: 1_000 + SCROLL_SPEED_SAMPLE_MS,
            viewportsPerSecond: 2.5,
        });
    });

    // A fling covering half a screenful in two frames is not in any doubt,
    // and the frames spent waiting out the sampling window are the ones its
    // speculation is most wasted in.
    it("reads a fling as soon as it has gone far enough to be one", () => {
        expect(scrolledTo(2_500, 1_033).viewportsPerSecond).toBeCloseTo(
            18.9,
            1,
        );
    });

    // Where the list was before the pause is not where this movement started,
    // so how long it took is unknowable. Charged the longest stretch that
    // counts as continuous, a PageDown still reads as the traversal it is.
    it("charges a movement after a pause the longest honest stretch", () => {
        expect(scrolledTo(2_800, 1_000 + SCROLL_IDLE_MS * 2)).toEqual({
            offset: 2_800,
            at: 1_000 + SCROLL_IDLE_MS * 2,
            // One screenful, charged over SCROLL_IDLE_MS.
            viewportsPerSecond: expect.closeTo(4.17, 2),
        });
    });

    // A jump the app wrote reads as a fling to anything watching the offset
    // alone. Left standing for the rest of the window it switches the lead
    // off over the settle at the landing site, where no row has a preview.
    it("drops a fast reading the stretch since has contradicted", () => {
        expect(
            sampleScrollSpeed({
                previous: { offset: 2_000, at: 1_000, viewportsPerSecond: 144 },
                offset: 2_010,
                at: 1_016,
                isScrolling: true,
                viewportHeight: VIEWPORT,
            }),
        ).toEqual({
            offset: 2_010,
            at: 1_016,
            viewportsPerSecond: expect.closeTo(0.78, 2),
        });
    });

    // Standing still is not slow scrolling, and a spurious reading taken off
    // a jump the app wrote would otherwise keep speculation switched off
    // through the settle at the landing site, where no row has a preview yet.
    it("reads a list that has come to rest as stopped", () => {
        expect(
            sampleScrollSpeed({
                previous: { offset: 2_000, at: 1_000, viewportsPerSecond: 144 },
                offset: 9_000,
                at: 1_016,
                isScrolling: false,
                viewportHeight: VIEWPORT,
            }),
        ).toEqual({ offset: 9_000, at: 1_016, viewportsPerSecond: 0 });
    });
});

describe("scrollSpeedAt", () => {
    const reading = { offset: 0, at: 1_000, viewportsPerSecond: 2.5 };

    it("stands while the list is still being scrolled", () => {
        expect(scrollSpeedAt(reading, 1_000 + SCROLL_IDLE_MS)).toBe(2.5);
    });

    // A list nobody is scrolling produces no events to say so, and the speed
    // the fling ended at would otherwise keep speculation switched off for as
    // long as the reader sat where it left them.
    it("reads a settled list as stopped", () => {
        expect(scrollSpeedAt(reading, 1_000 + SCROLL_IDLE_MS + 1)).toBe(0);
    });
});

describe("maxSpeculativeInFlight", () => {
    // A screen of a dense list is twenty rows rather than four, so that many
    // more are consumed per screenful of scrolling. A flat cap that keeps a
    // loose list ahead leaves a dense one permanently behind.
    it("asks for more at once when a screen holds more rows", () => {
        expect(maxSpeculativeInFlight(20)).toBeGreaterThan(
            maxSpeculativeInFlight(4),
        );
    });

    it("keeps a floor for a list of very tall rows", () => {
        expect(maxSpeculativeInFlight(1)).toBe(3);
    });

    // Past a point more concurrent requests only slow each other down, which
    // is the whole reason this cap exists.
    it("has a ceiling however dense the list gets", () => {
        expect(maxSpeculativeInFlight(500)).toBe(8);
    });
});

describe("admitForPrefetch", () => {
    // A visible card with nothing in it is the thing this exists to prevent,
    // and it is also the request most worth making.
    it("never holds back a row the reader is at", () => {
        expect(
            admitForPrefetch({ atReader: true, inFlight: 99, maxInFlight: 3 }),
        ).toBe(true);
    });

    it("lets speculation through while there is room", () => {
        expect(
            admitForPrefetch({ atReader: false, inFlight: 2, maxInFlight: 3 }),
        ).toBe(true);
    });

    // Firing a whole window at once makes the list worse than not prefetching
    // at all: the speculative requests go out alongside the ones for rows
    // being looked at, and all of them come back slower.
    it("holds speculation back once the cap is reached", () => {
        expect(
            admitForPrefetch({ atReader: false, inFlight: 3, maxInFlight: 3 }),
        ).toBe(false);
    });
});

describe("prefetchOrder", () => {
    const order = {
        range: { startIndex: 10, endIndex: 12 },
        window: { startIndex: 8, endIndex: 14 },
        highlightedIndex: -1,
        count: 100,
    };
    const indices = (input: Parameters<typeof prefetchOrder>[0]) =>
        prefetchOrder(input).map((row) => row.index);

    // Requests are served roughly in the order they are made, so a row nobody
    // is looking at must not go out in front of a card drawing a skeleton.
    it("asks for the rows on screen before the speculative ones", () => {
        expect(indices(order)).toEqual([10, 11, 12, 8, 9, 13, 14]);
    });

    it("counts the rows on screen as ones the reader is at", () => {
        expect(prefetchOrder(order)).toContainEqual({
            index: 10,
            atReader: true,
        });
        expect(prefetchOrder(order)).toContainEqual({
            index: 13,
            atReader: false,
        });
    });

    // The highlighted card is kept rendered and the action hotkeys act on it
    // there, so it is worth a preview however far the reader has scrolled on.
    it("reaches the highlighted row outside the window", () => {
        expect(indices({ ...order, highlightedIndex: 90 })).toEqual([
            10, 11, 12, 90, 8, 9, 13, 14,
        ]);
    });

    it("counts the highlighted row as one the reader is at", () => {
        expect(
            prefetchOrder({ ...order, highlightedIndex: 90 }),
        ).toContainEqual({ index: 90, atReader: true });
    });

    it("asks for the highlighted row once when it is also on screen", () => {
        expect(indices({ ...order, highlightedIndex: 11 })).toEqual([
            10, 11, 12, 8, 9, 13, 14,
        ]);
    });

    it("stays inside the list", () => {
        expect(
            indices({
                range: { startIndex: 0, endIndex: 1 },
                window: { startIndex: 0, endIndex: 4 },
                highlightedIndex: 9,
                count: 3,
            }),
        ).toEqual([0, 1, 2]);
    });

    it("asks for nothing before the list has said where it is", () => {
        expect(prefetchOrder({ ...order, range: null })).toEqual([]);
    });

    it("asks for nothing in an empty list", () => {
        expect(prefetchOrder({ ...order, count: 0 })).toEqual([]);
    });
});

describe("thumbnailWarmRange", () => {
    const window = { startIndex: 40, endIndex: 70 };
    const base = {
        window,
        highlightedIndex: 50,
        thumbnailsShownOnEveryCard: true,
        count: 500,
    };

    // The image is part of the card being scrolled towards, so it is wanted
    // wherever the preview is.
    it("follows the preview window when every card shows a thumbnail", () => {
        expect(thumbnailWarmRange(base)).toEqual(window);
    });

    // With thumbnails off the window is irrelevant — none of those cards will
    // draw one. The only card that will is the highlighted one, and the arrow
    // keys say where the highlight is going.
    it("follows the highlight when only it shows a thumbnail", () => {
        expect(
            thumbnailWarmRange({
                ...base,
                thumbnailsShownOnEveryCard: false,
            }),
        ).toEqual({
            startIndex: 50 - THUMBNAIL_NEIGHBOURS,
            endIndex: 50 + THUMBNAIL_NEIGHBOURS,
        });
    });

    it("warms nothing with no highlight and no thumbnails on the cards", () => {
        expect(
            thumbnailWarmRange({
                ...base,
                thumbnailsShownOnEveryCard: false,
                highlightedIndex: -1,
            }),
        ).toBeNull();
    });

    it("stays inside the list at either end", () => {
        expect(
            thumbnailWarmRange({
                ...base,
                thumbnailsShownOnEveryCard: false,
                highlightedIndex: 0,
            })?.startIndex,
        ).toBe(0);
        expect(
            thumbnailWarmRange({
                ...base,
                thumbnailsShownOnEveryCard: false,
                highlightedIndex: 499,
            })?.endIndex,
        ).toBe(499);
    });

    it("warms nothing for an empty list", () => {
        expect(thumbnailWarmRange({ ...base, count: 0 })).toBeNull();
    });
});
