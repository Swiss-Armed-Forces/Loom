import { RefObject, useEffect, useRef } from "react";

import { useAppDispatch } from "@app/hooks";
import { ensureViewPreview } from "@app/slices/searchSlice";
import { webApiGetFileThumbnail } from "@features/common/urls";

import {
    admitForPrefetch,
    MAX_PREFETCH_VIEWPORTS_PER_SECOND,
    MAX_PREVIEW_ATTEMPTS,
    maxSpeculativeInFlight,
    prefetchOrder,
    prefetchWindow,
    rowsPerViewport,
    thumbnailWarmRange,
    VisibleRange,
} from "./resultPrefetch";
import { ScrollMotion } from "./useResultVirtualizer";

export interface ResultPrefetchOptions {
    /** One entry per row, in rendered order. */
    orderedFileIds: string[];
    /** The rows genuinely on screen, before overscan. */
    range: VisibleRange | null;
    /** How tall a row currently is, measured or estimated. */
    rowEstimate: number;
    scrollRef: RefObject<HTMLDivElement | null>;
    getMotion: () => ScrollMotion;
    /** Thumbnail id per row, for the ones whose preview is already cached. */
    thumbnailIdFor: (fileId: string) => string | undefined;
    /** Where the highlight is, or -1. */
    highlightedIndex: number;
    /** False when only the highlighted card draws a thumbnail. */
    thumbnailsShownOnEveryCard: boolean;
    /** Counts the queries that have replaced the list; see the reset below. */
    resultsReplaced: number;
}

/**
 * Fetch previews for the rows the user is about to reach.
 *
 * A card renders complete the moment its preview is in the store and falls
 * back to a skeleton only when the cache is cold, so having the data in hand
 * is enough — the row does not also have to be mounted early. That is why this
 * works from the virtual range rather than from an observer on each card: an
 * observer cannot report a row that is not mounted, so it could never reach
 * further than the overscan, and it would cost one more IntersectionObserver
 * on every card.
 *
 * `ensureViewPreview` is guarded by `isPreviewFresh`, so asking twice for a
 * row already in hand costs nothing and the duplicates dedupe themselves.
 */
export const useResultPrefetch = ({
    orderedFileIds,
    range,
    rowEstimate,
    scrollRef,
    getMotion,
    thumbnailIdFor,
    highlightedIndex,
    thumbnailsShownOnEveryCard,
    resultsReplaced,
}: ResultPrefetchOptions) => {
    const dispatch = useAppDispatch();
    // Which rows have a preview in hand or a request out for one.
    //
    // `ensureViewPreview` only skips rows whose preview is already cached, and
    // a request in flight has not cached anything yet — so without this, every
    // row scrolled by re-asks for the whole window and the duplicates queue
    // ahead of the rows actually on screen. Measured: that makes the list
    // worse, not better.
    //
    // A row whose request came back with nothing is taken back out again, so
    // that the next pass asks for it. Keeping it would turn this from a record
    // of what has been answered into a promise never to ask, and the row would
    // sit as a skeleton for as long as the result set lasts.
    const requestedRef = useRef(new Set<string>());
    // Requests that came back with nothing, per row. `MAX_PREVIEW_ATTEMPTS`
    // says what this buys; a list reset clears it along with the record above,
    // because a new list is a new budget.
    const failuresRef = useRef(new Map<string, number>());
    // A new query resets the list; a new page only ever grows it and keeps the
    // row it starts with. Only the former is a reason to ask again.
    const listShapeRef = useRef({ first: "", length: 0, replaced: -1 });
    // Speculative requests still out. The rows the reader is at — on screen,
    // or the one the highlight is on — do not count against it.
    const inFlightRef = useRef(0);
    // Thumbnail URLs already handed to the browser. The cache serves the real
    // `<img>` when it mounts, so this only has to happen once per image.
    const warmedRef = useRef(new Set<string>());

    const startIndex = range?.startIndex ?? null;
    const endIndex = range?.endIndex ?? null;

    useEffect(() => {
        if (startIndex === null || endIndex === null) return;
        const viewportHeight = scrollRef.current?.clientHeight ?? 0;
        if (viewportHeight === 0) return;

        const first = orderedFileIds[0] ?? "";
        const shape = listShapeRef.current;
        // `resultsReplaced` counts every query that replaced the list, which
        // the first row's id cannot: the same search asked again returns the
        // same rows in the same order, so nothing here looks new even though
        // every preview behind it has just been discarded.
        if (
            resultsReplaced !== listShapeRef.current.replaced ||
            first !== shape.first ||
            orderedFileIds.length < shape.length
        ) {
            requestedRef.current = new Set();
            failuresRef.current = new Map();
        }
        // Held for the rest of the pass rather than read through the ref each
        // time: a list reset installs new ones, and a request settling after
        // that belongs to the list it was made for, not to the list now on
        // screen. Deleting its row from the new record would have the next
        // pass fire a duplicate of a request already out.
        const requested = requestedRef.current;
        const failures = failuresRef.current;
        listShapeRef.current = {
            first,
            length: orderedFileIds.length,
            replaced: resultsReplaced,
        };

        const motion = getMotion();
        // Above the threshold the rows are gone before a request for them
        // could return, and those requests queue ahead of the ones for the
        // rows the user actually stops on. The window narrows to what is on
        // screen — never below it, because a visible card with nothing in it
        // is the thing this exists to prevent.
        const includeLead =
            motion.viewportsPerSecond <= MAX_PREFETCH_VIEWPORTS_PER_SECOND;

        const rows = rowsPerViewport(viewportHeight, rowEstimate);
        const maxInFlight = maxSpeculativeInFlight(rows);
        const window = prefetchWindow({
            range: { startIndex, endIndex },
            count: orderedFileIds.length,
            rowsPerViewport: rows,
            direction: motion.direction,
            includeLead,
        });
        if (!window) return;

        const order = prefetchOrder({
            range: { startIndex, endIndex },
            window,
            highlightedIndex,
            count: orderedFileIds.length,
        });

        // The thumbnail is a separate request from the preview, and nothing
        // else asks for it until the `<img>` mounts — which, with thumbnails
        // off, is the moment of highlighting. Fetched at low priority so it
        // never gets in front of the previews above.
        const warm = thumbnailWarmRange({
            window,
            highlightedIndex,
            thumbnailsShownOnEveryCard,
            count: orderedFileIds.length,
        });
        if (warm) {
            for (let i = warm.startIndex; i <= warm.endIndex; i++) {
                const fileId = orderedFileIds[i];
                if (fileId === undefined) continue;
                const thumbnailId = thumbnailIdFor(fileId);
                if (thumbnailId === undefined) continue;
                const url = webApiGetFileThumbnail(fileId, thumbnailId);
                if (warmedRef.current.has(url)) continue;
                warmedRef.current.add(url);
                const image = new Image();
                image.fetchPriority = "low";
                image.src = url;
            }
        }

        for (const { index, atReader } of order) {
            const fileId = orderedFileIds[index];
            if (fileId === undefined) continue;
            if (requested.has(fileId)) continue;
            if ((failures.get(fileId) ?? 0) >= MAX_PREVIEW_ATTEMPTS) continue;

            if (
                !admitForPrefetch({
                    atReader,
                    inFlight: inFlightRef.current,
                    maxInFlight,
                })
            ) {
                // Not marked as asked for: the next scroll should pick it up
                // rather than skip it forever.
                continue;
            }

            // Recorded before the request goes out, so that the rows already
            // asked for are not asked for again while they are in flight.
            requested.add(fileId);
            const settled = dispatch(ensureViewPreview({ fileId }))
                .then((action) => {
                    if (ensureViewPreview.fulfilled.match(action)) return;
                    // The condition only turns a dispatch away for a row whose
                    // preview is already cached, which is a row that has been
                    // served.
                    if (action.meta.condition) return;
                    // The request left the card a skeleton. Forget the row so
                    // the next pass asks for it again, and spend one of the
                    // tries it is allowed.
                    requested.delete(fileId);
                    failures.set(fileId, (failures.get(fileId) ?? 0) + 1);
                })
                // A reducer throwing is the only way the dispatch rejects, and
                // nothing awaits this chain — so it would surface as an
                // unhandled rejection rather than where it happened.
                .catch(() => {});
            if (atReader) continue;
            inFlightRef.current += 1;
            void settled.finally(() => {
                inFlightRef.current -= 1;
            });
        }
    }, [
        startIndex,
        endIndex,
        orderedFileIds,
        rowEstimate,
        scrollRef,
        getMotion,
        thumbnailIdFor,
        highlightedIndex,
        thumbnailsShownOnEveryCard,
        resultsReplaced,
        dispatch,
    ]);
};
