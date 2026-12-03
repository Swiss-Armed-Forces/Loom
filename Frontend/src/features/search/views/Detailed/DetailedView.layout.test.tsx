import { configureStore } from "@reduxjs/toolkit";
import {
    act,
    cleanup,
    fireEvent,
    render,
    screen,
} from "@testing-library/react";
import { useRef } from "react";
import { Provider } from "react-redux";
import {
    afterEach,
    beforeAll,
    beforeEach,
    describe,
    expect,
    it,
    vi,
} from "vitest";

import commonReducer from "@app/slices/commonSlice";
import searchReducer, {
    bumpHighlightScroll,
    CardPreset,
    pageKey,
    FieldLayout,
    applyCardPreset,
    setFieldLayout,
    setHighlightedFileId,
} from "@app/slices/searchSlice";
import { SearchPanelContext } from "@features/search/views/SearchResults/SearchPanelContext";

import { DetailedView } from "./DetailedView";

vi.mock("@features/search/components", () => ({
    ResultCard: ({ fileId }: { fileId: string }) => (
        <div data-testid="result-card" data-file-id={fileId} />
    ),
    LoadMoreButton: () => <div data-testid="load-more" />,
    EmptySearchResults: () => <div data-testid="empty" />,
}));

const VIEWPORT_HEIGHT = 800;

/**
 * How tall a card is in each field layout.
 *
 * The point of this file: the layouts really do render cards of different
 * heights, so a measurement taken under one of them is wrong under the next.
 */
const ROW_HEIGHT: Record<FieldLayout, number> = {
    compact: 120,
    line: 48,
};

let currentLayout: FieldLayout = "compact";

/**
 * How tall a stacked card is, which the element preset decides.
 *
 * A preset drops whole elements, so the difference is large; getting it wrong
 * in the estimate is what puts rows on top of each other. Set by the tests
 * that change the preset, alongside the dispatch.
 */
let currentCardHeight = 260;

/**
 * A ResizeObserver the test can fire, standing in for the browser's.
 *
 * The global stub in `src/test/setup.ts` is inert, which would hide the
 * behaviour under test entirely: a row that stays mounted across a settings
 * change is never handed back to React's ref, so its ResizeObserver is the
 * only thing that can re-measure it.
 */
const observers: {
    cb: ResizeObserverCallback;
    targets: Set<Element>;
    self: ResizeObserver;
}[] = [];

class FakeResizeObserver implements ResizeObserver {
    private targets = new Set<Element>();
    constructor(cb: ResizeObserverCallback) {
        observers.push({ cb, targets: this.targets, self: this });
    }
    observe(target: Element) {
        this.targets.add(target);
    }
    unobserve(target: Element) {
        this.targets.delete(target);
    }
    disconnect() {
        this.targets.clear();
    }
}

const flushResizeObservers = () => {
    for (const { cb, targets, self } of observers) {
        const entries = [...targets].map(
            (target) =>
                ({
                    target,
                    borderBoxSize: [
                        {
                            blockSize: (target as HTMLElement).offsetHeight,
                            inlineSize: 1_200,
                        },
                    ],
                    contentRect: {
                        width: 1_200,
                        height: (target as HTMLElement).offsetHeight,
                    },
                }) as unknown as ResizeObserverEntry,
        );
        if (entries.length) cb(entries, self);
    }
};

const isScroller = (el: HTMLElement) => el.dataset.searchPanel !== undefined;
const isRow = (el: HTMLElement) => el.dataset.index !== undefined;

/**
 * Rows whose preview has arrived since they were placed.
 *
 * Walking the list quickly lands on cards that have not loaded yet, so what
 * gets measured is a skeleton and what ends up there is several times taller
 * — most of all the highlighted one, which shows every element.
 */
const grownRows = new Set<number>();

/** How much taller a card is once it has something to show. */
const GROWTH = 220;

/**
 * Cards are not all the same height — they hold different amounts of content
 * — and a uniform stand-in would hide exactly the errors this is looking for,
 * since every wrong guess would happen to be the right answer.
 */
const rowHeight = (index: number) =>
    (currentLayout === "compact"
        ? currentCardHeight
        : ROW_HEIGHT[currentLayout]) +
    (index % 5) * 17 +
    (grownRows.has(index) ? GROWTH : 0);

const heightOf = (el: HTMLElement) => {
    if (isScroller(el)) return VIEWPORT_HEIGHT;
    if (isRow(el)) return rowHeight(Number(el.dataset.index));
    return 0;
};

/** Every scroll the virtualizer writes, in order; jsdom implements none. */
const scrollWrites: number[] = [];

/** Where the panel is scrolled to; jsdom has no scrolling of its own. */
let scrollOffset = 0;

beforeAll(() => {
    HTMLElement.prototype.scrollTo = ((options: ScrollToOptions) => {
        scrollWrites.push(options.top ?? 0);
    }) as HTMLElement["scrollTo"];
    Object.defineProperty(HTMLElement.prototype, "scrollTop", {
        configurable: true,
        get(this: HTMLElement) {
            return isScroller(this) ? scrollOffset : 0;
        },
        set(this: HTMLElement, value: number) {
            if (isScroller(this)) scrollOffset = value;
        },
    });
    for (const prop of ["clientHeight", "offsetHeight"] as const) {
        Object.defineProperty(HTMLElement.prototype, prop, {
            configurable: true,
            get(this: HTMLElement) {
                return heightOf(this);
            },
        });
    }
    HTMLElement.prototype.getBoundingClientRect = function (this: HTMLElement) {
        const height = heightOf(this);
        // The scroller stays put and its content moves up under it, which is
        // what makes `measureScrollMargin` read the same margin at every
        // scroll position - it adds `scrollTop` back to cancel exactly this.
        const top = isScroller(this) ? 0 : -scrollOffset;
        return {
            top,
            left: 0,
            width: 1_200,
            height,
            bottom: top + height,
            right: 1_200,
            x: 0,
            y: top,
            toJSON: () => ({}),
        } as DOMRect;
    };
});

beforeEach(() => {
    // Per test rather than once, so that a suite restoring the globals it
    // stubbed does not take this one with it.
    vi.stubGlobal("ResizeObserver", FakeResizeObserver);
    observers.length = 0;
    scrollWrites.length = 0;
    scrollOffset = 0;
    grownRows.clear();
    currentLayout = "compact";
    currentCardHeight = 260;
});

/** What `updateQueryThunk` dispatches when a result set lands. */
const resultSetAction = ({
    pitId,
    query,
    idPrefix,
    count,
}: {
    pitId: string;
    query: string;
    idPrefix: string;
    count: number;
}) => ({
    type: "updateQueryThunk/fulfilled",
    payload: {
        query: {
            id: pitId,
            query,
            keepAlive: null,
            sortField: null,
            sortDirection: null,
            sortId: null,
            pageSize: null,
        },
        files: Array.from({ length: count }, (_, i) => ({
            fileId: `${idPrefix}-${i}`,
            sortId: [i],
        })),
        totalFiles: count,
    },
});

const storeWith = (resultCount: number) => {
    const store = configureStore({
        reducer: { search: searchReducer, common: commonReducer },
    });
    store.dispatch(
        resultSetAction({
            pitId: "pit-1",
            query: "foo",
            idPrefix: "f",
            count: resultCount,
        }),
    );
    return store;
};

const Harness = ({ store }: { store: ReturnType<typeof storeWith> }) => {
    const scrollRef = useRef<HTMLDivElement>(null);
    return (
        <Provider store={store}>
            <div data-search-panel data-testid="search-panel" ref={scrollRef}>
                <SearchPanelContext.Provider value={{ scrollRef }}>
                    <DetailedView />
                </SearchPanelContext.Provider>
            </div>
        </Provider>
    );
};

/** Each rendered row, in index order. */
const placedRows = () =>
    screen
        .getAllByTestId("result-card")
        .map((card) => card.parentElement as HTMLElement)
        .map((row) => ({ index: Number(row.dataset.index), row }))
        .sort((a, b) => a.index - b.index);

/** Where the window of rendered rows has been placed. */
const windowOffset = () => {
    const first = placedRows()[0]?.row;
    const win = first?.parentElement as HTMLElement | undefined;
    return Number(
        /translateY\((-?[\d.]+)px\)/.exec(win?.style.transform ?? "")?.[1] ??
            NaN,
    );
};

/**
 * Where the first rendered row belongs, from the row heights the test models.
 *
 * The list places one offset - the window's - and the rows inside it lay out
 * against each other, so this is the only placement arithmetic left to get
 * wrong. Getting it wrong shows as the list jumping, not as rows overlapping:
 * siblings in normal flow cannot be drawn on top of each other, so there is no
 * overlap for an assertion to catch and this offset is what the file asserts
 * instead.
 */
const expectedWindowOffset = () => {
    const first = placedRows()[0]?.index ?? 0;
    let top = 0;
    for (let i = 0; i < first; i += 1) top += rowHeight(i);
    return top;
};

describe("DetailedView under a layout change", () => {
    it("places the window correctly when the field layout resizes every card", () => {
        const store = storeWith(500);
        render(<Harness store={store} />);
        act(() => flushResizeObservers());

        expect(windowOffset()).toBeCloseTo(expectedWindowOffset(), 0);

        // The cards really do get shorter, the way they do in the browser.
        act(() => {
            currentLayout = "compact";
            store.dispatch(setFieldLayout("compact"));
        });
        act(() => flushResizeObservers());

        expect(windowOffset()).toBeCloseTo(expectedWindowOffset(), 0);
    });

    // The browser delivers resize notifications after the frame, so what the
    // user sees first is whatever the list drew without them. A row that was
    // already mounted is never handed back to React's ref, so this is its
    // only correction — and the frame before it arrives is the one that shows
    // cards on top of each other.
    it("places the window before the resize notifications arrive", () => {
        const store = storeWith(500);
        render(<Harness store={store} />);
        act(() => flushResizeObservers());

        act(() => {
            currentLayout = "compact";
            store.dispatch(setFieldLayout("compact"));
        });

        expect(windowOffset()).toBeCloseTo(expectedWindowOffset(), 0);
    });

    // The worst case: everything on screen with every element drawn, then
    // switched to the preset that draws the fewest.
    it("places the window when a preset shortens every card", async () => {
        const store = storeWith(500);
        currentCardHeight = 400;
        store.dispatch(applyCardPreset("full"));
        render(<Harness store={store} />);
        act(() => flushResizeObservers());

        expect(windowOffset()).toBeCloseTo(expectedWindowOffset(), 0);

        // Awaited because the rows are re-read in a microtask: reporting a
        // height makes the virtualizer notify, and its React adapter answers
        // a synchronous notification with `flushSync`, which React refuses
        // from inside a commit. The microtask still runs before the browser
        // paints, so the guarantee is the first frame, not the commit.
        await act(async () => {
            currentCardHeight = 180;
            store.dispatch(applyCardPreset("compact"));
        });

        expect(windowOffset()).toBeCloseTo(expectedWindowOffset(), 0);
    });

    // The reserved height is what the scrollbar describes. Every measured
    // height is cached against its row, so a settings change that resizes the
    // cards leaves the cache quoting a layout that is gone — and the list
    // would go on reserving room for cards nobody is looking at any more.
    it("reserves a height that follows the new card height", () => {
        const store = storeWith(500);
        render(<Harness store={store} />);
        act(() => flushResizeObservers());
        const reserved = () =>
            Number.parseInt(
                screen.getByTestId("virtual-list").style.height,
                10,
            );

        const before = reserved();

        act(() => {
            currentLayout = "line";
            store.dispatch(setFieldLayout("line"));
        });
        act(() => flushResizeObservers());

        // One line per card where the stacked layout drew several.
        expect(reserved()).toBeLessThan(before / 2);
    });

    it("places the window when the cards get taller", () => {
        const store = storeWith(500);
        currentLayout = "line";
        store.dispatch(setFieldLayout("line"));
        render(<Harness store={store} />);
        act(() => flushResizeObservers());

        expect(windowOffset()).toBeCloseTo(expectedWindowOffset(), 0);

        act(() => {
            currentLayout = "compact";
            store.dispatch(setFieldLayout("compact"));
        });
        act(() => flushResizeObservers());

        expect(windowOffset()).toBeCloseTo(expectedWindowOffset(), 0);
    });
});

/**
 * Placing the highlighted card is not something that can be done once.
 *
 * Walking the list quickly lands on cards whose preview has not arrived, so
 * the card the list places is a skeleton and the card that ends up there is
 * several times taller — and the scroll position that was right for the one
 * leaves the other hanging off the bottom of the viewport.
 */
describe("DetailedView when the highlighted card turns out taller", () => {
    const placeFarDownTheList = () => {
        const store = storeWith(500);
        store.dispatch(setHighlightedFileId("f-40"));
        store.dispatch(bumpHighlightScroll("smart"));
        render(<Harness store={store} />);
        act(() => flushResizeObservers());
        return store;
    };

    // Only that the card is placed again, not where: jsdom reports no
    // scrollHeight, so every offset the virtualizer resolves clamps to zero.
    // Where it lands is the virtualizer's own arithmetic over heights this
    // file models rather than renders, which is not ours to assert.
    it("places it again when its preview arrives", () => {
        placeFarDownTheList();
        const placements = scrollWrites.length;
        expect(placements).toBeGreaterThan(0);

        grownRows.add(40);
        act(() => flushResizeObservers());

        expect(scrollWrites.length).toBeGreaterThan(placements);
    });

    it("leaves the scroll alone once the user has taken it over", () => {
        placeFarDownTheList();
        const placements = scrollWrites.length;

        // A wheel is the user's, and a card that grows after they have
        // scrolled away from it must not pull them back to it.
        fireEvent.wheel(screen.getByTestId("search-panel"));
        grownRows.add(40);
        act(() => flushResizeObservers());

        expect(scrollWrites.length).toBe(placements);
    });
});

/**
 * The highlighted card is kept rendered however far the reader scrolls away
 * from it, because a dozen keyboard shortcuts reach it through the DOM. The
 * rendered rows are then two runs from two places in the list, and only one of
 * them is the one being read.
 */
describe("DetailedView when the highlight is left far up the list", () => {
    const offsetOf = (el: HTMLElement) =>
        Number(
            /translateY\((-?[\d.]+)px\)/.exec(el.style.transform)?.[1] ?? NaN,
        );
    const rowsIn = (el: HTMLElement, pinned: boolean) =>
        [...el.querySelectorAll<HTMLElement>("[data-index]")]
            .filter((row) => (row.dataset.pinned === "true") === pinned)
            .map((row) => ({ index: Number(row.dataset.index), row }));

    const AWAY = 30_000;

    const scrollAwayFromTheHighlight = () => {
        const store = storeWith(500);
        store.dispatch(setHighlightedFileId("f-3"));
        render(<Harness store={store} />);
        act(() => flushResizeObservers());
        // A wheel is the reader taking the scroll, which is what leaving a
        // highlight behind consists of.
        fireEvent.wheel(screen.getByTestId("search-panel"));
        act(() => {
            scrollOffset = AWAY;
            fireEvent.scroll(screen.getByTestId("search-panel"));
        });
        act(() => flushResizeObservers());
        return store;
    };

    it("draws the rows on screen at the reader's scroll position", () => {
        scrollAwayFromTheHighlight();
        const block = screen.getByTestId("virtual-window");
        const onScreen = rowsIn(block, false);

        expect(onScreen.length).toBeGreaterThan(0);
        expect(onScreen.every(({ index }) => index > 3)).toBe(true);
        // Within a screenful or so of where the reader is, the slack being the
        // overscan above the viewport. Placing it at the highlight instead is
        // tens of thousands of pixels out, which is the empty space.
        expect(Math.abs(offsetOf(block) - AWAY)).toBeLessThan(
            VIEWPORT_HEIGHT * 2,
        );
    });

    it("draws the highlighted card up where it belongs", () => {
        scrollAwayFromTheHighlight();
        const block = screen.getByTestId("virtual-window");
        const pinned = rowsIn(block, true);

        expect(pinned.map(({ index }) => index)).toEqual([3]);
        // The row is placed within the window, so where it lands in the list
        // is the two offsets together: near the top, where result 3 is.
        expect(offsetOf(pinned[0].row) + offsetOf(block)).toBeLessThan(
            VIEWPORT_HEIGHT * 2,
        );
    });

    // The reader scrolls past the card they highlighted, so a row crosses in
    // and out of the window's run. Remounting it there would tear down the
    // card — and `ResultCard` takes the focus when it mounts highlighted,
    // which would pull it out of whatever the reader was typing in.
    it("keeps the highlighted card mounted across the boundary", () => {
        scrollAwayFromTheHighlight();
        const card = () =>
            screen
                .getAllByTestId("result-card")
                .find((el) => el.dataset.fileId === "f-3");
        const before = card();
        expect(before).toBeDefined();

        act(() => {
            scrollOffset = 0;
            fireEvent.scroll(screen.getByTestId("search-panel"));
        });
        act(() => flushResizeObservers());

        expect(card()).toBe(before);
    });
});

/**
 * The anchor that holds the reader's place across a settings change is
 * corrected over the frames that follow it — which is long enough for the list
 * it took the anchor from to be replaced, or to go away altogether.
 */
describe("DetailedView when a layout change is overtaken", () => {
    const frames = new Map<number, FrameRequestCallback>();
    let nextFrameId = 1;

    // Frames under the test's control. jsdom runs them off a timer, which
    // fires once the test is over and says nothing about what the list does
    // between the change and the list moving on.
    beforeEach(() => {
        frames.clear();
        nextFrameId = 1;
        vi.stubGlobal("requestAnimationFrame", (cb: FrameRequestCallback) => {
            const id = nextFrameId;
            nextFrameId += 1;
            frames.set(id, cb);
            return id;
        });
        vi.stubGlobal("cancelAnimationFrame", (id: number) => {
            frames.delete(id);
        });
    });

    // Unmounted here rather than left to the cleanup the setup file runs,
    // which comes after this hook: a list taken down with the real frame
    // globals back in place hands the ids of this queue to jsdom's
    // `cancelAnimationFrame`, which knows nothing about them.
    afterEach(() => {
        cleanup();
        vi.unstubAllGlobals();
    });

    /** Run what is scheduled, and what those callbacks schedule in turn. */
    const drainFrames = () =>
        act(() => {
            for (let round = 0; round < 20 && frames.size > 0; round += 1) {
                const pending = [...frames.values()];
                frames.clear();
                for (const cb of pending) cb(round);
            }
        });

    const DEEP = 30_000;

    /** A reader deep in the list. */
    const readDeepInTheList = (store: ReturnType<typeof storeWith>) => {
        currentCardHeight = 400;
        store.dispatch(applyCardPreset("full"));
        const view = render(<Harness store={store} />);
        act(() => flushResizeObservers());
        act(() => {
            scrollOffset = DEEP;
            fireEvent.scroll(screen.getByTestId("search-panel"));
        });
        act(() => flushResizeObservers());
        return view;
    };

    /** Resize every card, which is what asks for the anchor to be held. */
    const resizeCards = (
        store: ReturnType<typeof storeWith>,
        preset: CardPreset,
        height: number,
    ) =>
        act(() => {
            currentCardHeight = height;
            store.dispatch(applyCardPreset(preset));
        });

    /** A reader deep in the list, who then shortens every card. */
    const shortenCardsPartWayDown = async (
        store: ReturnType<typeof storeWith>,
    ) => {
        const view = readDeepInTheList(store);
        resizeCards(store, "compact", 180);
        // Awaited: the correction starts in a microtask, once the heights
        // taken during the commit have been reported.
        await act(async () => {});
        return view;
    };

    it("stops correcting when the list unmounts", async () => {
        const store = storeWith(500);
        const view = await shortenCardsPartWayDown(store);
        expect(frames.size).toBeGreaterThan(0);

        view.unmount();

        expect(frames.size).toBe(0);
    });

    // The results panel closing on the same keystroke that changed the
    // preset. The microtasks the correction starts in are already queued by
    // then and nothing can take them back, so the first thing the chain does
    // has to be to ask whether it is still wanted — the scroller it writes to
    // belongs to the panel and outlives the list.
    it("does not correct a list that unmounted before its first frame", async () => {
        const store = storeWith(500);
        const view = readDeepInTheList(store);

        resizeCards(store, "compact", 180);
        const writes = scrollWrites.length;
        const offset = scrollOffset;
        view.unmount();
        await act(async () => {});

        expect(frames.size).toBe(0);
        expect(scrollWrites.length).toBe(writes);
        expect(scrollOffset).toBe(offset);
    });

    it("stops correcting as soon as a new query goes out", async () => {
        const store = storeWith(500);
        await shortenCardsPartWayDown(store);
        expect(frames.size).toBeGreaterThan(0);

        // `pending` first, as the real sequence has it: the rows are still the
        // old ones and their ids have not moved, but the view has already
        // been taken to the top of the result set that is coming.
        await act(async () => {
            store.dispatch({
                type: "updateQueryThunk/pending",
                meta: { requestId: "r-2" },
            });
        });
        const writes = scrollWrites.length;

        drainFrames();

        expect(scrollWrites.length).toBe(writes);
        expect(frames.size).toBe(0);
    });

    it("writes no scroll once the anchored list is gone", async () => {
        const store = storeWith(500);
        await shortenCardsPartWayDown(store);
        expect(frames.size).toBeGreaterThan(0);

        // The list the anchor was taken from is gone, and the shorter one
        // that replaced it has no row at the anchor's index at all.
        await act(async () => {
            store.dispatch({
                type: "updateQueryThunk/pending",
                meta: { requestId: "r-2" },
            });
            store.dispatch(
                resultSetAction({
                    pitId: "pit-2",
                    query: "bar",
                    idPrefix: "g",
                    count: 20,
                }),
            );
        });
        const writes = scrollWrites.length;

        drainFrames();

        expect(scrollWrites.length).toBe(writes);
        expect(frames.size).toBe(0);
    });

    // The commonest way a correction is interrupted: the thumbnail width
    // slider dispatches on every step of a drag, and each step is another
    // layout change. One correction per step, all alive at once and each
    // holding a different anchor position, is what they fight over.
    it("drops the first correction when a second layout change starts", async () => {
        const store = storeWith(500);
        await shortenCardsPartWayDown(store);
        const firstRun = [...frames.keys()];
        expect(firstRun.length).toBeGreaterThan(0);

        resizeCards(store, "standard", 260);
        await act(async () => {});

        // Nothing the first correction scheduled is still waiting to run, and
        // the second has frames of its own: one correction, not two holding
        // the anchor at two different places.
        expect(firstRun.filter((id) => frames.has(id))).toEqual([]);
        expect(frames.size).toBeGreaterThan(0);
    });

    // A page is appended to the list the anchor was taken from, which is the
    // list the reader is still in. The indices around the anchor do not move
    // and the correction has to run to the end.
    it("keeps correcting when a page is appended", async () => {
        const store = storeWith(500);
        await shortenCardsPartWayDown(store);
        expect(frames.size).toBeGreaterThan(0);

        await act(async () => {
            store.dispatch({
                type: "fetchNextPageThunk/fulfilled",
                payload: {
                    files: Array.from({ length: 20 }, (_, i) => ({
                        fileId: `f-${500 + i}`,
                        sortId: [500 + i],
                    })),
                    pageKey: pageKey(store.getState().search.query, [499]),
                    fromStaged: false,
                },
            });
        });
        // The page is what the rest of this test is about, and an action the
        // slice does not take leaves it asserting nothing.
        expect(store.getState().search.resultOrder).toHaveLength(520);
        const writes = scrollWrites.length;

        drainFrames();

        // Only that it went on correcting. There is no count of frames left to
        // assert against here: the scroll the correction hands the virtualizer
        // re-arms itself until the scroller reaches the target, and jsdom's
        // never moves, so frames of the virtualizer's own stay pending.
        expect(scrollWrites.length).toBeGreaterThan(writes);
    });
});

/**
 * Picking a card with the mouse is not a request to move it.
 *
 * The card being pointed at is on screen by definition, and the one thing it
 * must not do is leave from under the pointer. So the keyboard, the folder
 * tree and the chat all bump `highlightScrollRequest` and a click deliberately
 * does not — `ResultCard` dispatches `setHighlightedFileId` on its own.
 */
describe("DetailedView when the mouse moves the highlight", () => {
    const settled = () => {
        const store = storeWith(500);
        render(<Harness store={store} />);
        act(() => flushResizeObservers());
        return store;
    };

    it("does not scroll a card that was clicked", () => {
        const store = settled();
        const placements = scrollWrites.length;

        // What a click is, from the list's point of view: the scroller sees
        // the mousedown, and the highlight changes without a request. Both
        // halves matter — the mousedown is what tells the correction below
        // that the user is driving.
        fireEvent.mouseDown(screen.getByTestId("search-panel"));
        act(() => {
            store.dispatch(setHighlightedFileId("f-41"));
        });

        expect(scrollWrites.length).toBe(placements);
    });

    // Without this the test above would pass just as well on a list that never
    // scrolls for anyone.
    it("still scrolls when the keyboard asks for it", () => {
        const store = settled();
        const placements = scrollWrites.length;

        act(() => {
            store.dispatch(setHighlightedFileId("f-41"));
            store.dispatch(bumpHighlightScroll("smart"));
        });

        expect(scrollWrites.length).toBeGreaterThan(placements);
    });
});
