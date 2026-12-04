import {
    defaultRangeExtractor,
    measureElement,
    observeElementOffset,
    observeElementRect,
    Range,
    useVirtualizer,
    Virtualizer,
} from "@tanstack/react-virtual";
import {
    RefCallback,
    RefObject,
    useCallback,
    useLayoutEffect,
    useMemo,
    useReducer,
    useRef,
    useState,
} from "react";

import { SCROLL_PADDING_PX } from "./highlightScroll";
import {
    sampleScrollSpeed,
    ScrollDirection,
    scrollSpeedAt,
    ScrollSpeedSample,
} from "./resultPrefetch";

/**
 * Rows kept rendered either side of the viewport.
 *
 * Four rather than one or two for a reason beyond smooth scrolling: the cards'
 * IntersectionObservers have to report a card out of view *before* it is
 * unmounted, or the in-view bookkeeping is left to the unmount cleanup. A
 * margin of a few rows keeps the observer the primary path.
 */
const OVERSCAN = 4;

/**
 * Starting guess at a row's height, per spacing.
 *
 * These are estimates, not measurements: they only ever apply to rows that
 * have not been rendered yet, and every row is measured for real the first
 * time it comes into view. Only the starting guess, at that — the estimate the
 * list actually places unmeasured rows at is re-derived at runtime from the
 * `ESTIMATE_QUANTILE` of the heights measured so far; see
 * `estimateFromMeasured`.
 *
 * Guess high rather than low. A row placed at a larger offset than it needs
 * leaves a gap that closes as it is measured; one placed at a smaller offset
 * is drawn over its neighbour until then. A card is laid out tight, which
 * trims padding and line height and removes no fields, so it is nowhere near
 * as short as an empty one.
 */
const STACKED_ROW_ESTIMATE = 180;

/**
 * The line layout draws one line of fields, so it is a different order of
 * height from the stacked layout and cannot take the same starting guess.
 */
const LINE_ROW_ESTIMATE = 40;

/**
 * Rows of one result set the estimate is derived from before it stops being
 * refined.
 *
 * A screenful or two already settles it, and the cap is what keeps the sort
 * below cheap enough to run from the virtualizer's change callback. It counts
 * within a result set: the next query starts the sample over, so the cap never
 * freezes the estimate on a corpus the reader has left.
 */
const ESTIMATE_SAMPLE_CAP = 256;

/** Which measured row the estimate is taken from, once they are in order. */
const ESTIMATE_QUANTILE = 0.8;

/**
 * How far the estimate has to move, as a fraction of the one in hand, before
 * the unmeasured rows are placed again at it.
 *
 * Applying a refinement rebuilds every row's offset from index 0, and the
 * quantile's selected rank steps along as the sample grows — so a list
 * scrolled through row by row would pay that rebuild for a pixel, tens of
 * thousands of rows at a time. A twentieth of a row is well inside the error
 * an estimate carries anyway, and below what shows at the top of the viewport.
 */
const ESTIMATE_APPLY_FRACTION = 0.05;

/**
 * How long a width change is left to settle before the rows are re-measured.
 *
 * A window being dragged narrower delivers a resize a frame, and each one
 * invalidates every height the list has, so taking them all again per frame
 * is a sweep of the rendered window against a width the reader is still
 * moving.
 */
export const REWRAP_SETTLE_MS = 100;

/**
 * How the search panel's scroller is found when its own ref is not attached
 * yet. Rendered by `SearchResults`, which owns that element.
 */
const SCROLLER_MARK = "[data-search-panel]";

/**
 * A row height to place unmeasured rows at, from the rows measured so far.
 *
 * A quantile rather than the mean, to keep the bias the constants above are
 * written with: a row placed further down than it needs leaves a gap that
 * closes the moment it is measured, while one placed too close is drawn over
 * its neighbour until then. `fallback` stands in until something is measured —
 * the constants are only ever a first guess, and a corpus of short mails and
 * one of scanned reports do not have the same rows at all.
 */
export const estimateFromMeasured = (
    sizes: Iterable<number>,
    fallback: number,
    cap: number,
): number => {
    const sample: number[] = [];
    for (const size of sizes) {
        sample.push(size);
        if (sample.length >= cap) break;
    }
    if (sample.length === 0) return fallback;
    sample.sort((a, b) => a - b);
    const at = Math.min(
        sample.length - 1,
        Math.floor(sample.length * ESTIMATE_QUANTILE),
    );
    return Math.round(sample[at]);
};

export interface ResultVirtualizerOptions {
    /** One entry per card, in rendered order. */
    orderedFileIds: string[];
    /**
     * Counts the queries that have taken the view off the reader's position.
     *
     * Bumped as a query goes out as well as when it lands, which is what the
     * anchor correction below needs: the window between the two is the one
     * where the old rows are still rendered and the view has already been
     * taken to the top of the result set that is coming. A correction in
     * flight is abandoned whenever this changes, because the place it is
     * holding is no longer where the reader is.
     */
    resultsReplaced: number;
    /**
     * Counts the result sets that have landed.
     *
     * Every measured height and the estimate drawn from them belong to the
     * result set they were taken from, and are thrown away whenever this
     * changes. Fulfilment and nothing else: between a query going out and its
     * first page arriving the rows on screen are still the old ones, and a
     * query that fails leaves them there for good, so throwing their heights
     * away on the way out would leave the list quoting a guess for a corpus it
     * has measured.
     */
    resultsLanded: number;
    /** Index that must stay rendered however far it is scrolled away. */
    stickyIndex: number | null;
    /** True while the fields are drawn as one line per card. */
    lineLayout: boolean;
    /**
     * Changes whenever anything that decides a row's height changes.
     *
     * Every measured height is cached against the row it was taken from, so a
     * settings change that makes the cards taller or shorter leaves the whole
     * cache describing a layout that is gone — rows get placed at offsets
     * computed from heights they no longer have, and they overlap. The cache
     * is thrown away whenever this changes, so this has to account for
     * everything that resizes a card: the spacing, the field layout, the row
     * chrome, which fields are shown and how wide their columns are.
     */
    layoutSignature: string;
    /**
     * The scroller the list is inside, owned by the search panel.
     *
     * React attaches a child's ref before an ancestor's, so on the commit
     * where the panel and the list mount together this is still empty at the
     * moment the list arrives. The panel marks its scroller with
     * `SCROLLER_MARK`, which is what the first measurement falls back to.
     */
    scrollRef: RefObject<HTMLDivElement | null>;
}

export type ResultVirtualizer = Virtualizer<HTMLDivElement, HTMLDivElement>;

/** How the list is moving, for callers deciding whether to speculate. */
export interface ScrollMotion {
    direction: ScrollDirection;
    /** Screenfuls a second, which is what "fast" means to the reader. */
    viewportsPerSecond: number;
}

export interface ResultVirtualizerHandle {
    virtualizer: ResultVirtualizer;
    /**
     * Attach to the element the rows are laid out in, inside the scroller.
     *
     * Its parent has to be the element holding everything between the
     * scroller and the list, because that is the box this watches: wrapping
     * the list in one more element moves the watched box inside the chrome,
     * and nothing above the list is noticed moving again.
     *
     * A callback rather than a ref object handed in: the list is rendered
     * only once there are results, which is several renders after this hook
     * first runs, and a ref object quietly filled in on a later render tells
     * the hook nothing. The callback is the moment the element exists, which
     * is the first moment anything can be measured against it.
     */
    listRef: RefCallback<HTMLDivElement>;
    /**
     * Record one row's height, now.
     *
     * For the moment a row's content changes under it - a skeleton becoming a
     * card when its preview lands, most of all. The ResizeObserver reports
     * that too, but only after the frame it happened in, and until it does the
     * row below is drawn over it.
     */
    recordHeight: (index: number, height: number) => void;
    /**
     * How the list is moving, right now.
     *
     * A getter reading a ref rather than state: it changes on every scroll
     * frame, and re-rendering the list for it would cost more than it saves.
     */
    getMotion: () => ScrollMotion;
}

/**
 * Only report a scroller that actually has a size.
 *
 * The search panel stays mounted and is hidden with `display: none`, which
 * leaves it with no layout box: every rect reads zero. Taken at face value
 * that collapses the rendered range to a single row and unmounts the list, so
 * returning to the tab would rebuild it from nothing. Holding the last real
 * height instead means the window survives the round trip.
 */
const observeNonZeroRect: typeof observeElementRect = (instance, cb) =>
    observeElementRect(instance, (rect) => {
        if (rect.height === 0 && rect.width === 0) return;
        cb(rect);
    });

/**
 * Sample how fast the list is being scrolled, on the virtualizer's own
 * scroll listener.
 *
 * The positions the virtualizer notifies with cannot be divided by the time
 * between them: it notifies many times a frame while rows are being measured.
 * A scroll event is the browser's own coalescing of that, one a frame, and
 * the virtualizer already has a listener for it — wrapping that one rather
 * than adding a second also settles the order, so a prefetch triggered by the
 * virtualizer's reaction reads the event that triggered it rather than the
 * one before. The subscription follows the scroll element the way the rect
 * observer beside it does.
 *
 * `isScrolling` is the same report the virtualizer nulls `scrollDirection`
 * on, so both halves of `ScrollMotion` go idle together.
 */
export const sampleOffsetInto =
    (speed: RefObject<ScrollSpeedSample>): typeof observeElementOffset =>
    (instance, cb) => {
        // Anchored where the list already is, so the first reading spans a
        // stretch of scrolling rather than the whole session up to it.
        speed.current = {
            offset: instance.scrollElement?.scrollTop ?? 0,
            at: performance.now(),
            viewportsPerSecond: 0,
        };
        return observeElementOffset(instance, (offset, isScrolling) => {
            speed.current = sampleScrollSpeed({
                previous: speed.current,
                offset,
                at: performance.now(),
                isScrolling,
                // The rect the virtualizer holds rather than the element's
                // own `clientHeight`: this runs inside a scroll event, where
                // the tree is dirty and reading the element forces a layout.
                viewportHeight: instance.scrollRect?.height ?? 0,
            });
            cb(offset, isScrolling);
        });
    };

/**
 * Refuse a row measurement of zero, and keep the height already in hand.
 *
 * The same `display: none` leaves every *row* without a layout box too, and a
 * hidden row measures 0px. Both of the virtualizer's measurement paths — the
 * ResizeObserver it puts on each row, and the measurement a row takes when it
 * mounts — record that, and a row recorded as nothing tall shrinks the total
 * size, which moves the scroll offset, which renders a different window, whose
 * rows are then measured at zero in their turn. Left unguarded, that runaway
 * walks the result list hundreds of rows away from where the reader left it
 * within seconds, and further the longer the list stays hidden.
 */
export const measureNonZero: typeof measureElement = (
    element,
    entry,
    instance,
) => {
    const size = measureElement(element, entry, instance);
    if (size > 0) return size;
    const index = instance.indexFromElement(element);
    const key = instance.options.getItemKey(index);
    return (
        instance.itemSizeCache.get(key) ?? instance.options.estimateSize(index)
    );
};

export const useResultVirtualizer = ({
    orderedFileIds,
    resultsReplaced,
    resultsLanded,
    stickyIndex,
    lineLayout,
    layoutSignature,
    scrollRef,
}: ResultVirtualizerOptions): ResultVirtualizerHandle => {
    // The list element, for the callbacks below that read it. Filled in by the
    // ref callback this hook returns.
    const listElementRef = useRef<HTMLDivElement | null>(null);
    // Read inside callbacks the virtualizer holds onto, so they must not go
    // stale and must not change the callbacks' identity.
    const orderedFileIdsRef = useRef(orderedFileIds);
    orderedFileIdsRef.current = orderedFileIds;
    // The replacement count the correction below is running under. Written by
    // an effect at the bottom of this hook rather than by the render, so that
    // a correction started by an earlier effect of the same commit sees it
    // change: a value the render has already brought up to date names the new
    // result set at the very moment the correction asks whether it is still in
    // the old one, and the guard can then never fire.
    const resultsReplacedRef = useRef(resultsReplaced);
    const stickyIndexRef = useRef(stickyIndex);
    stickyIndexRef.current = stickyIndex;
    const rowEstimate = lineLayout ? LINE_ROW_ESTIMATE : STACKED_ROW_ESTIMATE;
    // The estimate the layout as it stands places its unmeasured rows at,
    // which is what `estimateSize` answers with.
    const estimateRef = useRef(rowEstimate);
    // The estimate the rows measured so far ask for. Applied to the ref above
    // by an effect rather than here, because every unmeasured row moves with
    // it and the reader has to be put back where they were while that happens.
    const [refinedEstimate, setRefinedEstimate] = useState(rowEstimate);
    // The constant the estimate starts from, for the callback below, which the
    // virtualizer holds onto and which must not close over a stale one.
    const rowEstimateRef = useRef(rowEstimate);
    rowEstimateRef.current = rowEstimate;
    // How many rows the estimate in hand was derived from. Also the guard
    // against re-deriving it on every notification: the measured heights are
    // only worth another look once there are more of them.
    const sampledRowsRef = useRef(0);

    // Distance from the top of the scrollable content to the top of the list:
    // the column header, when the layout draws one. State rather than a ref,
    // because the virtualizer takes it as an option and so has to be handed a
    // new one when it moves. Seeded at zero, which is the list sitting flush
    // against the top of the scroller: the measurement replaces it in the
    // layout the list first appears in, so the seed only ever covers the
    // frames before there is a list at all.
    const [scrollMargin, setScrollMargin] = useState(0);

    const getScrollElement = useCallback(() => scrollRef.current, [scrollRef]);
    const estimateSize = useCallback(() => estimateRef.current, []);
    const getItemKey = useCallback(
        (index: number) => orderedFileIdsRef.current[index] ?? index,
        [],
    );

    // The highlighted card is found through the DOM by about a dozen keyboard
    // shortcuts — the action hotkeys click a button inside it — so it has to
    // stay rendered even when it is nowhere near the viewport. Without this
    // they fail silently the moment the user scrolls away from the highlight.
    const rangeExtractor = useCallback((range: Range) => {
        const visible = defaultRangeExtractor(range);
        const sticky = stickyIndexRef.current;
        if (sticky === null || visible.includes(sticky)) return visible;
        return [...visible, sticky].sort((a, b) => a - b);
    }, []);

    // Rows that have not been rendered yet are placed at the estimate, and the
    // further the list is jumped the more of them stand between the scroll
    // position and the card being scrolled to. Feeding the heights already
    // taken back into the guess is what keeps that error small enough for the
    // placement to converge in a frame or two rather than visibly hunting.
    const refreshEstimate = useCallback((instance: ResultVirtualizer) => {
        const measured = instance.itemSizeCache;
        // Only worth another look once there are more heights than the guess
        // in hand was drawn from. Fewer means the cache has just been emptied
        // for a fresh layout and is about to be filled again, which is no
        // corpus to judge from.
        if (measured.size <= sampledRowsRef.current) return;
        if (sampledRowsRef.current >= ESTIMATE_SAMPLE_CAP) return;
        sampledRowsRef.current = measured.size;
        setRefinedEstimate(
            estimateFromMeasured(
                measured.values(),
                rowEstimateRef.current,
                ESTIMATE_SAMPLE_CAP,
            ),
        );
    }, []);

    // How the list is moving. Kept in refs and read through a getter: this
    // changes on every scroll frame, and putting it in state would re-render
    // the whole list for something only the prefetcher asks about.
    //
    // The direction comes from the virtualizer, which recomputes it from
    // every offset it is reported — a write that moves the list sets it just
    // as a gesture does — and nulls it when the list comes to rest. The speed
    // is read from the scroll events underneath that, over a stretch long
    // enough that the offset a measurement compensation moves is a fraction
    // of a viewport rather than a speed (see `SCROLL_SPEED_SAMPLE_MS`), and
    // is zeroed on the same report that nulls the direction.
    const directionRef = useRef<ScrollDirection>(null);
    const speedRef = useRef<ScrollSpeedSample>({
        offset: 0,
        at: 0,
        viewportsPerSecond: 0,
    });
    const observeScrollOffset = useMemo(
        () => sampleOffsetInto(speedRef),
        [speedRef],
    );

    const trackDirection = useCallback((instance: ResultVirtualizer) => {
        directionRef.current = instance.scrollDirection;
    }, []);

    /**
     * Re-render the list after a row's height changed.
     *
     * The virtualizer records the new height and says so, but while the list
     * is being scrolled its React adapter can leave the rows standing at the
     * offsets of the previous render for a tenth of a second - long enough to
     * watch one card sit on top of the next even though the measurement it is
     * placed from is already right. Coalesced into a microtask so a sweep over
     * every rendered row costs one render, not one per row.
     */
    const [, bumpRows] = useReducer((count: number) => count + 1, 0);
    const redrawQueuedRef = useRef(false);
    const redrawRows = useCallback(() => {
        if (redrawQueuedRef.current) return;
        redrawQueuedRef.current = true;
        queueMicrotask(() => {
            redrawQueuedRef.current = false;
            bumpRows();
        });
    }, []);

    const handleChange = useCallback(
        (instance: ResultVirtualizer) => {
            refreshEstimate(instance);
            trackDirection(instance);
        },
        [refreshEstimate, trackDirection],
    );

    const getMotion = useCallback(
        (): ScrollMotion => ({
            direction: directionRef.current,
            // Read against the clock rather than taken as it stands, for the
            // list that stops without the scroller reporting that it has:
            // the speed it was last moving at is not the speed it is moving
            // at now.
            viewportsPerSecond: scrollSpeedAt(
                speedRef.current,
                performance.now(),
            ),
        }),
        [],
    );

    const virtualizer = useVirtualizer<HTMLDivElement, HTMLDivElement>({
        count: orderedFileIds.length,
        getScrollElement,
        estimateSize,
        getItemKey,
        rangeExtractor,
        observeElementOffset: observeScrollOffset,
        observeElementRect: observeNonZeroRect,
        measureElement: measureNonZero,
        overscan: OVERSCAN,
        scrollMargin,
        // The band the highlighted card is kept inside. `scrollToIndex` aligns
        // to these, so a card is never placed flush against an edge.
        scrollPaddingStart: SCROLL_PADDING_PX,
        scrollPaddingEnd: SCROLL_PADDING_PX,
        onChange: handleChange,
    });

    const measureScrollMargin = useCallback(() => {
        const list = listElementRef.current;
        // React attaches the list's ref before the panel's, so a list that
        // mounts in the same commit as its panel is handed an empty scroller
        // ref and finds the element through the panel's mark instead.
        const scroller =
            scrollRef.current ?? list?.closest<HTMLDivElement>(SCROLLER_MARK);
        if (!list || !scroller) return;
        const scrollerRect = scroller.getBoundingClientRect();
        // A rect of nothing at all is an element with no layout box — before
        // first layout, or inside a collapsed ancestor — and the rects inside
        // it read zero too. Subtracting those gives a margin of zero, which
        // is a reading of nothing rather than the list sitting flush with the
        // top of the scroller.
        if (scrollerRect.height === 0 && scrollerRect.width === 0) return;
        const margin =
            list.getBoundingClientRect().top -
            scrollerRect.top +
            scroller.scrollTop;
        // Guarded: this runs from layout effects and from a ResizeObserver
        // that the virtualizer's own notifications re-trigger, and setting an
        // unchanged value would loop.
        setScrollMargin((current) =>
            Math.abs(current - margin) < 1 ? current : margin,
        );
    }, [scrollRef]);

    /**
     * Record a row's height so it survives the estimate moving afterwards.
     *
     * `resizeItem` treats a report that matches the size the row is currently
     * laid out at as a no-op, and after `measure()` that size *is* the
     * estimate — so a row whose real height happens to equal the estimate
     * never reaches the cache at all. It goes on following the estimate, and
     * the moment the estimate is re-derived from the rows around it, the row
     * is laid out at a height it does not have: a permanent overlap that only
     * a resize of that row can clear. Nudging the report by a pixel first
     * forces the height in.
     */
    const recordHeight = useCallback(
        (index: number, height: number) => {
            const key = virtualizer.options.getItemKey(index);
            const before = virtualizer.itemSizeCache.get(key);
            virtualizer.resizeItem(index, height);
            if (!virtualizer.itemSizeCache.has(key)) {
                virtualizer.resizeItem(index, height + 1);
                virtualizer.resizeItem(index, height);
            }
            if (before !== height) redrawRows();
        },
        [redrawRows, virtualizer],
    );

    /**
     * Take the heights of the rows that are on screen, as they are now.
     *
     * In a microtask rather than inline. Reporting a height makes the
     * virtualizer notify, and its React adapter answers a synchronous
     * notification with `flushSync` — which React refuses from inside the
     * commit a layout effect runs in, and says so. A microtask runs once the
     * commit has finished and still before the browser paints, so the rows are
     * placed correctly on the first frame either way.
     */
    const reportRenderedRows = useCallback(() => {
        if (!listElementRef.current) return;
        queueMicrotask(() => {
            const list = listElementRef.current;
            if (!list) return;
            // Rebuild the offsets before reporting into them: a report is
            // compared against them, and against a discarded layout it would
            // read as no change and be dropped.
            virtualizer.getVirtualItems();
            for (const row of list.querySelectorAll<HTMLElement>(
                "[data-index]",
            )) {
                const index = Number(row.dataset.index);
                if (Number.isNaN(index)) continue;
                // A row React has taken out of the document between the commit
                // and this microtask measures zero. Recording that would
                // collapse the row to nothing, lift everything below it, and
                // drag the estimate down with it.
                if (!row.isConnected) continue;
                const height = row.offsetHeight;
                if (height === 0) continue;
                // Reported through `resizeItem` rather than `measureElement`,
                // which declines to measure while the list is scrolling.
                recordHeight(index, height);
            }
        });
    }, [recordHeight, virtualizer]);

    /**
     * Throw away every cached height and take them again.
     *
     * The two halves belong together. `measure()` only empties the cache, and
     * React hands an element to `measureElement` solely when it mounts — so
     * the rows already on screen would be left at the estimate while
     * rendering at their real height, drawn over each other until their
     * ResizeObserver reported, a frame or more later.
     */
    const remeasure = useCallback(() => {
        virtualizer.measure();
        // The heights the estimate in hand was derived from have just been
        // thrown away with the rest, so it is worth deriving again from the
        // first of the new ones — including when it had already settled on its
        // sample cap.
        sampledRowsRef.current = 0;
        reportRenderedRows();
    }, [reportRenderedRows, virtualizer]);

    /**
     * Put the estimate back to the starting guess for this spacing.
     *
     * Separate from `remeasure` because the two answer different questions.
     * Every caller of `remeasure` has had the heights invalidated under it,
     * which a container resize does as surely as a new query — but a resize
     * leaves the reader in the same corpus, whose rows are still the height
     * they were, so the refined estimate goes on describing them and the
     * offset they place the reader at goes on meaning what it did. Only a
     * corpus the estimate was never drawn from asks for the guess back.
     */
    const resetEstimate = useCallback(() => {
        estimateRef.current = rowEstimateRef.current;
        setRefinedEstimate(rowEstimateRef.current);
    }, []);

    /**
     * Lay every row out again against the estimate as it stands, keeping the
     * heights already measured, and answer how far that moved one row.
     *
     * The virtualizer rebuilds its offsets from index 0 when the count, the
     * scroll margin or the key function changes, and otherwise only from the
     * lowest row whose height has been reported since. The estimate is not
     * among the things it watches, so a changed one would otherwise be picked
     * up at the next page append — applied to every unmeasured row at once,
     * with nothing holding the reader's place. `measure()` is the one call
     * that puts the rebuild back at index 0; it empties the height cache on
     * the way, so the heights go back in before anything reads them.
     *
     * Nothing may resolve the measurements between the `measure()` and the
     * restore. They are memoised against a version counter that `measure()`
     * bumps and that writing the cache back does not, so a `getVirtualItems()`
     * or `getTotalSize()` inside that window would memoise a set in which
     * every row stands at the estimate, and it would stand until some row is
     * resized.
     */
    const relayoutAroundRow = useCallback(
        (anchorIndex: number | null): number => {
            const before =
                anchorIndex === null
                    ? undefined
                    : virtualizer.measurementsCache[anchorIndex]?.start;
            const measured = new Map(virtualizer.itemSizeCache);
            virtualizer.measure();
            for (const [key, size] of measured) {
                virtualizer.itemSizeCache.set(key, size);
            }
            if (anchorIndex === null || before === undefined) return 0;
            // Resolves the offsets, so that the anchor's new one can be read.
            virtualizer.getVirtualItems();
            const after = virtualizer.measurementsCache[anchorIndex]?.start;
            return after === undefined ? 0 : after - before;
        },
        [virtualizer],
    );

    /**
     * Take the list element, and watch the container it is laid out in.
     *
     * The container holds everything between the top of the scroller and the
     * top of the list, so both of the things that invalidate a measurement
     * show up as it resizing:
     *
     * - Its height moving means what sits above the list — the container's
     *   padding, whichever column header the field layout draws — is a
     *   different height, so the list starts somewhere else. A header wraps
     *   when the window narrows, with no settings change to notice.
     * - Its width is what every card wraps against, and a rewrapped card is a
     *   different height, so every cached height describes a layout that is
     *   gone.
     *
     * The first measurement is taken here rather than left to the observer,
     * so it runs in the commit the list appears in and is painted with it;
     * the observer is left with the movement that comes after.
     *
     * The margin is left alone while the list is being scrolled. Nothing
     * above the list moves then, while the container's height follows the
     * list's, which the virtualizer rewrites on every row it measures — so
     * this is delivered most frames of a scroll, inside the same observer
     * batch that measured those rows.
     */
    const listRef = useCallback<RefCallback<HTMLDivElement>>(
        (node) => {
            listElementRef.current = node;
            if (!node) return;
            measureScrollMargin();
            reportRenderedRows();
            const container = node.parentElement;
            let rewrap: ReturnType<typeof setTimeout> | null = null;
            let lastWidth = container?.getBoundingClientRect().width ?? 0;
            const observer = new ResizeObserver(([entry]) => {
                // The width off the entry rather than the element: this runs
                // in the observer's own dispatch, where a callback ahead of
                // it may already have dirtied the layout.
                const width = entry.contentRect.width;
                // A width of zero is a container with no layout box — before
                // first layout, or inside a collapsed ancestor — and not a
                // window the reader has narrowed. Re-measuring then places
                // the highlight against heights of zero.
                if (width !== 0 && width !== lastWidth) {
                    lastWidth = width;
                    if (rewrap) clearTimeout(rewrap);
                    rewrap = setTimeout(remeasure, REWRAP_SETTLE_MS);
                }
                if (!virtualizer.isScrolling) measureScrollMargin();
            });
            if (container) observer.observe(container);
            return () => {
                observer.disconnect();
                if (rewrap) clearTimeout(rewrap);
                listElementRef.current = null;
            };
        },
        [measureScrollMargin, remeasure, reportRenderedRows, virtualizer],
    );

    /**
     * Keep the row at the top of the viewport where it is on screen while the
     * list is laid out again.
     *
     * The reader's place is held by the row they are looking at, not by the
     * pixel offset: the rows above them are about to be a different height, so
     * the same offset lands somewhere else entirely. Without the anchor,
     * changing the spacing moves the first visible result by a hundred places.
     *
     * Over frames, and by reading the row back out of the DOM, because the
     * heights it is holding against are not known yet: they arrive in a
     * microtask, the rows lay out against them in the frame after that, and
     * rows further down are measured as they are reached. A change that moves
     * no height — the estimate the unmeasured rows are placed at — is
     * arithmetic instead, and is corrected in one write without any of this.
     *
     * Returns the correction's cleanup, for the effect that asked for it.
     */
    const holdFirstVisibleRow = useCallback(
        (layOutAgain: () => void): (() => void) | undefined => {
            const scroller = scrollRef.current;
            const anchorIndex = virtualizer.range?.startIndex ?? null;
            // Which result set the anchor was taken from. The correction below
            // runs over the frames after this one, and a query replacing the
            // list inside them leaves the index naming a card the reader has
            // never seen — or, past the end of a shorter result set, nothing
            // at all.
            const anchorResults = resultsReplacedRef.current;
            // Where that row sits on screen right now. Holding it there is
            // exact, where scrolling to its computed offset is only as good as
            // the heights guessed for every row above it.
            const anchorTop =
                anchorIndex === null || !scroller
                    ? null
                    : (
                          listElementRef.current?.querySelector<HTMLElement>(
                              `[data-index="${anchorIndex}"]`,
                          ) ?? null
                      )?.getBoundingClientRect().top;
            layOutAgain();
            if (anchorIndex === null || anchorTop == null || !scroller) return;
            // Over several frames, not once: the heights arrive in a
            // microtask, the rows lay out against them in the frame after
            // that, and rows further down are measured as they are reached.
            // Correcting until the anchor stops moving is what holds it
            // exactly, where a single correction leaves the reader tens of
            // results adrift.
            let framesLeft = 10;
            let frame: number | null = null;
            let cancelled = false;
            // Whether the virtualizer is carrying a scroll command of this
            // correction's. `scrollToIndex` is not a single write: the
            // virtualizer re-arms a frame loop of its own until the target is
            // reached, and one left running goes on retargeting an index this
            // correction has stopped moving towards.
            let commanded = false;
            const releaseScroll = () => {
                if (!commanded) return;
                commanded = false;
                virtualizer.cancelScroll();
            };
            const hold = () => {
                // The list the anchor was taken from is being replaced, so
                // holding its place in it is holding nothing: a new result set
                // opens at the top, and that is the reader's position now.
                if (resultsReplacedRef.current !== anchorResults) {
                    releaseScroll();
                    return;
                }
                const row = listElementRef.current?.querySelector<HTMLElement>(
                    `[data-index="${anchorIndex}"]`,
                );
                framesLeft -= 1;
                if (row) {
                    const moved = row.getBoundingClientRect().top - anchorTop;
                    if (Math.abs(moved) > 0.5) scroller.scrollTop += moved;
                } else {
                    // A change can be large enough that the same scroll offset
                    // now lands on an entirely different part of the list,
                    // leaving the anchor outside the rendered window. Bring it
                    // back into view first, then keep correcting: the next
                    // frame will find it and place it exactly.
                    virtualizer.scrollToIndex(anchorIndex, { align: "start" });
                    commanded = true;
                }
                if (framesLeft > 0) {
                    frame = requestAnimationFrame(hold);
                    return;
                }
                // The last frame hands the scroll back here rather than
                // leaving it to the cleanup, which runs arbitrarily later — by
                // when the command the virtualizer is carrying may be the
                // highlight's or the tour's, and cancelling it would leave
                // that one half placed.
                releaseScroll();
            };
            queueMicrotask(() =>
                queueMicrotask(() => {
                    if (!cancelled) hold();
                }),
            );
            return () => {
                // All three are needed: the chain starts in a microtask, which
                // nothing can take back once queued, goes on in frames, which
                // outlive the effect that asked for them, and hands the
                // virtualizer a scroll that runs on frames of its own.
                cancelled = true;
                if (frame !== null) cancelAnimationFrame(frame);
                releaseScroll();
            };
        },
        [scrollRef, virtualizer],
    );

    // Every cached height describes the layout it was taken under, so a
    // settings change invalidates all of them at once.
    const firstLayoutRef = useRef(true);
    useLayoutEffect(() => {
        const applyLayout = () => {
            // The same settings also move the list itself — a column header
            // appears, the container's padding changes — so where it starts
            // has to be re-read along with how tall its rows are.
            measureScrollMargin();
            // The spacing decides how tall a row is, so the guess that belongs
            // to it is the one for the spacing now in force and the rows
            // measured under it are a corpus of their own.
            resetEstimate();
            remeasure();
        };
        if (firstLayoutRef.current) {
            firstLayoutRef.current = false;
            applyLayout();
            return;
        }
        return holdFirstVisibleRow(applyLayout);
    }, [
        layoutSignature,
        holdFirstVisibleRow,
        measureScrollMargin,
        remeasure,
        resetEstimate,
    ]);

    // The rows measured so far ask for a different estimate from the one the
    // list is laid out at. It is applied here and nowhere else, so that the
    // offsets of every unmeasured row move in one go rather than whenever the
    // virtualizer next happens to rebuild them.
    //
    // The reader is put back by arithmetic, not by the frame loop above: no
    // height changes here, only where the unmeasured rows are placed, so how
    // far the reader's own row moved is a number the rebuild already knows and
    // one write settles it. That matters for more than the cost — refinements
    // arrive while the reader is scrolling, and a correction spread over the
    // following ten frames cannot tell a row that moved because the estimate
    // changed from one that moved because they scrolled, so it would write
    // their own scrolling back out from under them.
    useLayoutEffect(() => {
        const applied = estimateRef.current;
        if (
            Math.abs(refinedEstimate - applied) <
            applied * ESTIMATE_APPLY_FRACTION
        ) {
            return;
        }
        estimateRef.current = refinedEstimate;
        const moved = relayoutAroundRow(virtualizer.range?.startIndex ?? null);
        const scroller = scrollRef.current;
        if (scroller && Math.abs(moved) > 0.5) scroller.scrollTop += moved;
    }, [refinedEstimate, relayoutAroundRow, scrollRef, virtualizer]);

    // A measured height belongs to the card it was taken from in the result
    // set it was taken from: the highlight snippets differ, the
    // temporary-card chip is there or not, `stale` changes the surface. The
    // estimate drawn from those heights describes that corpus and no other —
    // a mailbox of one-line mails places nothing in a list of scanned
    // reports. So both go when the result set does.
    //
    // Nothing is held across this one: a new result set opens at the top,
    // which is where the view is being taken anyway.
    const firstResultsRef = useRef(true);
    useLayoutEffect(() => {
        if (firstResultsRef.current) {
            firstResultsRef.current = false;
            return;
        }
        resetEstimate();
        remeasure();
    }, [resultsLanded, remeasure, resetEstimate]);

    // Last, so that every correction above captures the count it was started
    // under and then watches this move past it. Were this written during the
    // render instead, a correction started in the same commit as a query would
    // read the new count as its own and go on holding a place in a list the
    // reader has left.
    useLayoutEffect(() => {
        resultsReplacedRef.current = resultsReplaced;
    }, [resultsReplaced]);

    return { virtualizer, listRef, recordHeight, getMotion };
};
