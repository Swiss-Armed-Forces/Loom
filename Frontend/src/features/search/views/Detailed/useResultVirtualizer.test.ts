import { act, renderHook } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ScrollSpeedSample } from "./resultPrefetch";
import {
    estimateFromMeasured,
    measureNonZero,
    ResultVirtualizer,
    REWRAP_SETTLE_MS,
    sampleOffsetInto,
    useResultVirtualizer,
} from "./useResultVirtualizer";

const FALLBACK = 260;

/** A virtualizer with one row measured, as `measureNonZero` reads it. */
const instanceWith = (cached?: number) =>
    ({
        indexFromElement: () => 7,
        itemSizeCache: new Map(cached === undefined ? [] : [["row-7", cached]]),
        options: {
            horizontal: false,
            getItemKey: (index: number) => `row-${index}`,
            estimateSize: () => FALLBACK,
        },
    }) as never;

const reported = (blockSize: number) =>
    ({ borderBoxSize: [{ blockSize, inlineSize: 0 }] }) as never;

describe("measureNonZero", () => {
    it("takes the height the row reports", () => {
        expect(
            measureNonZero(null as never, reported(180), instanceWith(90)),
        ).toBe(180);
    });

    it("keeps the measured height when a hidden row reports nothing", () => {
        // A row inside a panel that has been switched away from has no layout
        // box. Recording the zero shrinks the list under the reader.
        expect(
            measureNonZero(null as never, reported(0), instanceWith(90)),
        ).toBe(90);
    });

    it("falls back to the estimate for a row never measured", () => {
        expect(measureNonZero(null as never, reported(0), instanceWith())).toBe(
            FALLBACK,
        );
    });
});

describe("estimateFromMeasured", () => {
    it("falls back while nothing has been measured", () => {
        expect(estimateFromMeasured([], FALLBACK, 256)).toBe(FALLBACK);
    });

    it("guesses high rather than average", () => {
        // One tall card among short ones. The mean would be 140, which places
        // the tall row's neighbour on top of it until it is measured; the
        // estimate has to err the other way, towards a gap that closes.
        const sizes = [100, 100, 100, 100, 400];

        const estimate = estimateFromMeasured(sizes, FALLBACK, 256);

        expect(estimate).toBeGreaterThan(100);
        expect(estimate).toBeLessThanOrEqual(400);
    });

    it("tracks the corpus rather than the starting guess", () => {
        // Rows measuring nothing like the constant they started from — short
        // mails where it expected scanned reports. The guess has to follow.
        const sizes = Array.from({ length: 40 }, () => 90);

        expect(estimateFromMeasured(sizes, FALLBACK, 256)).toBe(90);
    });

    it("stops after the sample cap", () => {
        // Everything past the cap is ignored, so the tail cannot move the
        // answer however long the list gets.
        const sizes = [...Array(4).fill(100), ...Array(1_000).fill(900)];

        expect(estimateFromMeasured(sizes, FALLBACK, 4)).toBe(100);
    });
});

describe("sampleOffsetInto", () => {
    const VIEWPORT = 800;

    afterEach(() => {
        vi.restoreAllMocks();
    });

    /** What the virtualizer's own scroll observer reads off the instance. */
    const instanceOn = (scroller: HTMLElement) =>
        ({
            scrollElement: scroller,
            targetWindow: window,
            scrollRect: { width: 600, height: VIEWPORT },
            options: {
                horizontal: false,
                isRtl: false,
                useScrollendEvent: false,
                isScrollingResetDelay: 150,
            },
        }) as never;

    /** A scroller jsdom will let a test move, having no layout of its own. */
    const scrollerAt = (scrollTop: number) => {
        const scroller = document.createElement("div");
        Object.defineProperty(scroller, "scrollTop", {
            value: scrollTop,
            writable: true,
        });
        return scroller;
    };

    const attach = (
        scroller: HTMLElement,
        speed: { current: ScrollSpeedSample },
    ) => sampleOffsetInto(speed)(instanceOn(scroller), () => {});

    it("reads the speed off the scroller and stops once detached", () => {
        const scroller = scrollerAt(0);
        const speed = { current: { offset: 0, at: 0, viewportsPerSecond: 0 } };
        const clock = vi.spyOn(performance, "now").mockReturnValue(1_000);

        const detach = attach(scroller, speed);
        scroller.scrollTop = 400;
        clock.mockReturnValue(1_120);
        scroller.dispatchEvent(new Event("scroll"));

        expect(speed.current.viewportsPerSecond).toBeCloseTo(4.17, 2);

        const sampled = speed.current;
        detach?.();
        scroller.scrollTop = 0;
        clock.mockReturnValue(1_240);
        scroller.dispatchEvent(new Event("scroll"));

        expect(speed.current).toBe(sampled);
    });

    // A list that opens where the reader left it is not a list that has just
    // been scrolled there: without the anchor the whole restored position is
    // read as one movement and the lead is switched off for nothing.
    it("anchors on where the list already is", () => {
        const scroller = scrollerAt(9_000);
        const speed = { current: { offset: 0, at: 0, viewportsPerSecond: 0 } };
        const clock = vi.spyOn(performance, "now").mockReturnValue(1_000);

        attach(scroller, speed);
        scroller.scrollTop = 9_040;
        clock.mockReturnValue(1_120);
        scroller.dispatchEvent(new Event("scroll"));

        expect(speed.current.viewportsPerSecond).toBeCloseTo(0.42, 2);
    });
});

describe("measuring the list against its scroller", () => {
    /** The width the container is laid out at until a test narrows it. */
    const WIDTH = 600;

    /** jsdom lays nothing out, so every rect a measurement reads is set here. */
    const rectAt = (
        element: HTMLElement,
        top: number,
        height = 0,
        width = WIDTH,
    ) => {
        element.getBoundingClientRect = () =>
            ({
                top,
                bottom: top + height,
                left: 0,
                right: width,
                width,
                height,
            }) as DOMRect;
    };

    /** No layout box at all, which is what a collapsed ancestor leaves. */
    const collapse = (...elements: HTMLElement[]) => {
        for (const element of elements) rectAt(element, 0, 0, 0);
    };

    /** How far the column header above the list pushes it down. */
    const HEADER = 40;

    const observers: { cb: ResizeObserverCallback; targets: Element[] }[] = [];

    /** The global stub is inert, and this suite is about what it reports. */
    class RecordingResizeObserver implements ResizeObserver {
        private targets: Element[] = [];
        constructor(cb: ResizeObserverCallback) {
            observers.push({ cb, targets: this.targets });
        }
        observe(target: Element) {
            this.targets.push(target);
        }
        unobserve() {}
        disconnect() {
            this.targets.length = 0;
        }
    }

    const resize = (target: Element, width = WIDTH) => {
        const entry = { contentRect: { width } } as ResizeObserverEntry;
        for (const { cb, targets } of observers) {
            if (targets.includes(target)) cb([entry], null as never);
        }
    };

    let previousObserver: typeof ResizeObserver;

    beforeEach(() => {
        previousObserver = globalThis.ResizeObserver;
        vi.stubGlobal("ResizeObserver", RecordingResizeObserver);
        observers.length = 0;
    });

    afterEach(() => {
        vi.useRealTimers();
        // Restored by hand rather than with `unstubAllGlobals`: the inert
        // observer the test setup installs goes in through `stubGlobal` too,
        // so the value vitest holds as the original is `undefined`, and
        // unstubbing would leave the rest of the file with no
        // `ResizeObserver` at all.
        vi.stubGlobal("ResizeObserver", previousObserver);
        document.body.replaceChildren();
    });

    /** The scroller, the container it holds, and the list inside that. */
    const panel = () => {
        const scroller = document.createElement("div");
        const container = document.createElement("div");
        const list = document.createElement("div");
        container.append(list);
        scroller.append(container);
        // The mark the search panel's scroller carries, which is how the
        // list finds it before the panel's own ref is attached.
        scroller.setAttribute("data-search-panel", "");
        document.body.append(scroller);
        // The viewport the virtualizer reads, which it takes off the element
        // rather than out of a rect, and which jsdom reports as zero.
        Object.defineProperty(scroller, "clientWidth", { value: WIDTH });
        Object.defineProperty(scroller, "clientHeight", { value: 800 });
        rectAt(scroller, 0, 800);
        rectAt(container, 0, 800);
        rectAt(list, HEADER);
        return { scroller, container, list };
    };

    const listIn = (
        scroller: HTMLDivElement | null,
        fileIds: string[] = ["a", "b", "c"],
    ) => {
        const scrollRef = { current: scroller };
        return renderHook(() =>
            useResultVirtualizer({
                orderedFileIds: fileIds,
                resultsReplaced: 0,
                resultsLanded: 0,
                stickyIndex: null,
                lineLayout: false,
                layoutSignature: "",
                scrollRef,
            }),
        );
    };

    /** Where the first row is drawn, which is the margin in effect. */
    const firstRowTop = (virtualizer: ResultVirtualizer) =>
        virtualizer.getVirtualItems()[0].start;

    describe("the scroll margin", () => {
        it("is measured when the list arrives after the first render", () => {
            const { scroller, list } = panel();
            const { result } = listIn(scroller);

            // Every app start and every first search: the list is rendered
            // only once there are results, so for the renders before that
            // there is nothing to measure against.
            expect(firstRowTop(result.current.virtualizer)).toBe(0);

            act(() => {
                result.current.listRef(list);
            });

            expect(firstRowTop(result.current.virtualizer)).toBe(HEADER);
        });

        it("is measured through the panel's mark before its ref lands", () => {
            const { list } = panel();
            // React attaches a child's ref before an ancestor's, so a list
            // mounting in the same commit as the panel is handed an empty
            // scroller ref.
            const { result } = listIn(null);

            act(() => {
                result.current.listRef(list);
            });

            expect(result.current.virtualizer.options.scrollMargin).toBe(
                HEADER,
            );
        });

        it("is measured again when what sits above the list moves", () => {
            const { scroller, container, list } = panel();
            const { result } = listIn(scroller);
            act(() => {
                result.current.listRef(list);
            });

            // The header above the list wraps as the window narrows. Nothing
            // the list is told about changes, and no row is a different
            // height.
            rectAt(list, HEADER * 2);
            act(() => resize(container));

            expect(firstRowTop(result.current.virtualizer)).toBe(HEADER * 2);
        });

        it("is left where it is while the list is being scrolled", () => {
            const { scroller, container, list } = panel();
            const { result } = listIn(scroller);
            act(() => {
                result.current.listRef(list);
            });

            // The container's height follows the list's, which the
            // virtualizer rewrites on every row it measures, so this arrives
            // most frames of a scroll. Nothing above the list has moved.
            result.current.virtualizer.isScrolling = true;
            rectAt(list, HEADER * 2);
            act(() => resize(container));

            expect(firstRowTop(result.current.virtualizer)).toBe(HEADER);
        });

        it("is left where it is while the list has no layout box", () => {
            const { scroller, container, list } = panel();
            const { result } = listIn(scroller);
            act(() => {
                result.current.listRef(list);
            });

            // Every rect reads zero, which subtracts to a margin of zero -
            // the same number as a list sitting flush with the top of the
            // scroller.
            collapse(scroller, container, list);
            act(() => resize(container, 0));

            expect(firstRowTop(result.current.virtualizer)).toBe(HEADER);
        });

        it("is left where it is once the list has gone away", () => {
            const { scroller, container, list } = panel();
            const { result } = listIn(scroller);
            let detach: (() => void) | void = undefined;
            act(() => {
                detach = result.current.listRef(list);
            });

            // Results go empty, so the list is unmounted while the panel
            // around it stays. A header moving afterwards describes a layout
            // no row is drawn in.
            expect(detach).toBeTypeOf("function");
            act(() => {
                if (detach) detach();
            });
            rectAt(list, HEADER * 2);
            act(() => resize(container));

            expect(firstRowTop(result.current.virtualizer)).toBe(HEADER);
        });
    });

    it("drops the measured heights once a width change has settled", () => {
        vi.useFakeTimers();
        const { scroller, container, list } = panel();
        const { result } = listIn(scroller);
        act(() => {
            result.current.listRef(list);
        });
        result.current.virtualizer.itemSizeCache.set("a", 120);

        // Every card wraps against the container's width, so a height taken
        // at the old width describes a layout that is gone. A window dragged
        // narrower delivers a resize a frame, and the heights are only worth
        // taking again at the width the reader stops at.
        act(() => resize(container, WIDTH / 2));
        expect(result.current.virtualizer.itemSizeCache.size).toBe(1);
        act(() => {
            vi.advanceTimersByTime(REWRAP_SETTLE_MS);
        });

        expect(result.current.virtualizer.itemSizeCache.size).toBe(0);
    });
});
