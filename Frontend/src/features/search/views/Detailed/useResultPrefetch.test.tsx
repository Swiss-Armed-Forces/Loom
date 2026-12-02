import { configureStore, Middleware } from "@reduxjs/toolkit";
import { renderHook, waitFor } from "@testing-library/react";
import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import { ReactNode, RefObject } from "react";
import { Provider } from "react-redux";
import {
    afterAll,
    afterEach,
    beforeAll,
    beforeEach,
    describe,
    expect,
    it,
} from "vitest";

import searchReducer, {
    ensureViewPreview,
    fetchPreview,
    updateQuery,
} from "@app/slices/searchSlice";

import { MAX_PREVIEW_ATTEMPTS } from "./resultPrefetch";
import { ResultPrefetchOptions, useResultPrefetch } from "./useResultPrefetch";

const VIEWPORT_HEIGHT = 800;
// A screenful is one row, which keeps the prefetch window small enough to
// state in a test: two rows of lead ahead and one behind — 1.5 and 0.5
// viewports, rounded up.
const ROW_HEIGHT = VIEWPORT_HEIGHT;
// Twenty rows to a screenful, the density at which the cap on speculative
// requests bites: the window reaches much further than one pass may ask for.
const DENSE_ROW_HEIGHT = VIEWPORT_HEIGHT / 20;

/** Every file asked for, in the order the requests arrived. */
const requested: string[] = [];
/** Files whose preview request answers with a 503 rather than a preview. */
const failing = new Set<string>();

const server = setupServer(
    http.get(/\/v1\/files\/([^/]+)\/preview$/, ({ request }) => {
        const fileId = new URL(request.url).pathname.split("/").slice(-2)[0];
        requested.push(fileId);
        if (failing.has(fileId)) {
            return HttpResponse.json(
                { detail: "preview failed" },
                { status: 503 },
            );
        }
        return HttpResponse.json({
            file_id: fileId,
            name: fileId,
            path: `/${fileId}`,
        });
    }),
);

beforeAll(() => server.listen({ onUnhandledRequest: "error" }));
afterEach(() => server.resetHandlers());
afterAll(() => server.close());

/** An action the store saw, as much of one as these tests read. */
interface RecordedAction {
    type: string;
    meta?: { arg?: { fileId?: string } };
}

// The hook's record of what it has asked for lives above the network, and the
// HTTP layer dedupes concurrent requests for the same preview — so a second
// dispatch for a row already in flight never reaches the handler above. The
// dispatches are where that shows.
const recorder =
    (recorded: RecordedAction[]): Middleware =>
    () =>
    (next) =>
    (action) => {
        recorded.push(action as RecordedAction);
        return next(action);
    };

const makeStore = (recorded: RecordedAction[]) =>
    configureStore({
        reducer: { search: searchReducer },
        middleware: (getDefaultMiddleware) =>
            getDefaultMiddleware().concat(recorder(recorded)),
    });

interface Fixture {
    store: ReturnType<typeof makeStore>;
    orderedFileIds: string[];
    recorded: RecordedAction[];
}

// Each case gets its own file ids: the HTTP dedupe in `getFilePreview` is a
// module-level map keyed on the file and the query, so a request still open
// when a case ends would be joined rather than re-sent by the next one.
const storeWith = (prefix: string, resultCount: number): Fixture => {
    const recorded: RecordedAction[] = [];
    const store = makeStore(recorded);
    const orderedFileIds = Array.from(
        { length: resultCount },
        (_, i) => `${prefix}-${i}`,
    );
    store.dispatch({
        type: updateQuery.fulfilled.type,
        payload: {
            query: {
                id: "pit-1",
                query: "foo",
                keepAlive: null,
                sortField: null,
                sortDirection: null,
                sortId: null,
                pageSize: null,
            },
            files: orderedFileIds.map((fileId, i) => ({
                fileId,
                sortId: [i],
            })),
            totalFiles: resultCount,
        },
    });
    return { store, orderedFileIds, recorded };
};

interface PrefetchProps {
    startIndex: number;
    endIndex: number;
    highlightedIndex?: number;
}

// Stable across renders, as all three are at the real call site: the scroller
// is a ref, and the two callbacks are `useCallback`s with no dependencies. A
// fresh identity each render would re-run the effect whether or not the
// viewport moved, which is the thing these cases are about.
const SCROLL_REF = {
    current: { clientHeight: VIEWPORT_HEIGHT },
    // jsdom has no layout, so the scroller only has to report a height.
} as unknown as RefObject<HTMLDivElement | null>;
const MOTION = { direction: "forward" as const, viewportsPerSecond: 0 };
const getMotion = () => MOTION;
const thumbnailIdFor = () => undefined;

const renderPrefetch = (
    { store, orderedFileIds }: Fixture,
    initial: PrefetchProps,
    rowEstimate: number = ROW_HEIGHT,
) => {
    const options = ({
        startIndex,
        endIndex,
        highlightedIndex = -1,
    }: PrefetchProps): ResultPrefetchOptions => ({
        orderedFileIds,
        range: { startIndex, endIndex },
        rowEstimate,
        scrollRef: SCROLL_REF,
        getMotion,
        thumbnailIdFor,
        highlightedIndex,
        thumbnailsShownOnEveryCard: false,
        resultsReplaced: 0,
    });
    return renderHook(
        (props: PrefetchProps) => useResultPrefetch(options(props)),
        {
            initialProps: initial,
            wrapper: ({ children }: { children: ReactNode }) => (
                <Provider store={store}>{children}</Provider>
            ),
        },
    );
};

/** Preview requests the handler answered for a file. */
const asksFor = (fileId: string) =>
    requested.filter((asked) => asked === fileId).length;

/** Preview requests the handler answered for a row past `index`. */
const asksAhead = (prefix: string, index: number) =>
    requested.filter(
        (asked) =>
            asked.startsWith(`${prefix}-`) &&
            Number(asked.slice(prefix.length + 1)) > index,
    ).length;

/** Times the hook asked the store for a file's preview. */
const dispatchesFor = ({ recorded }: Fixture, fileId: string) =>
    recorded.filter(
        (action) =>
            action.type === ensureViewPreview.pending.type &&
            action.meta?.arg?.fileId === fileId,
    ).length;

/** Fill the cache for a stretch of rows, as a pass over them would. */
const cacheRows = async (fixture: Fixture, from: number, to: number) => {
    for (let i = from; i <= to; i++) {
        await fixture.store.dispatch(
            fetchPreview({ fileId: fixture.orderedFileIds[i] }),
        );
    }
};

describe("useResultPrefetch", () => {
    beforeEach(() => {
        requested.length = 0;
        failing.clear();
    });

    it("asks again for a row whose preview request failed", async () => {
        const fixture = storeWith("retried", 10);
        failing.add("retried-0");
        const { rerender } = renderPrefetch(fixture, {
            startIndex: 0,
            endIndex: 0,
        });
        await waitFor(() => expect(asksFor("retried-0")).toBe(1));

        // The reader scrolls on by a row, which is what next asks for the
        // window. retried-0 is still in it, and still has nothing to draw.
        rerender({ startIndex: 1, endIndex: 1 });

        await waitFor(() => expect(asksFor("retried-0")).toBe(2));
    });

    it("asks once for a row whose preview arrived", async () => {
        const fixture = storeWith("served", 10);
        const { rerender } = renderPrefetch(fixture, {
            startIndex: 0,
            endIndex: 0,
        });
        await waitFor(() =>
            expect(
                fixture.store.getState().search.files["served-0"].preview,
            ).not.toBeNull(),
        );

        rerender({ startIndex: 1, endIndex: 1 });

        // Row 3 enters the window for the first time with this pass, so its
        // request is what says the pass has run. Waiting on a row the first
        // pass already asked for would resolve before the second had started.
        await waitFor(() => expect(asksFor("served-3")).toBe(1));
        expect(asksFor("served-0")).toBe(1);
        expect(dispatchesFor(fixture, "served-0")).toBe(1);
    });

    // The rows behind the viewport are the half-screenful just scrolled past,
    // which is cached by construction. Asking for them again spends the
    // speculative budget on rows that are already in hand, and the rows ahead
    // — the whole point of the lead — get none of it.
    it("keeps asking ahead when the rows behind are already cached", async () => {
        const fixture = storeWith("dense", 100);
        await cacheRows(fixture, 40, 49);
        const { rerender } = renderPrefetch(
            fixture,
            { startIndex: 50, endIndex: 50 },
            DENSE_ROW_HEIGHT,
        );
        await waitFor(() => expect(asksFor("dense-50")).toBe(1));

        rerender({ startIndex: 51, endIndex: 51 });

        await waitFor(() => expect(asksAhead("dense", 51)).toBeGreaterThan(0));
    });

    it("stops asking for a row whose preview keeps failing", async () => {
        const fixture = storeWith("broken", 12);
        failing.add("broken-0");
        // Highlighted, so the row stays worth asking for however far the
        // viewport travels from it.
        const { rerender } = renderPrefetch(fixture, {
            startIndex: 0,
            endIndex: 0,
            highlightedIndex: 0,
        });
        await waitFor(() => expect(asksFor("broken-0")).toBe(1));

        for (let i = 1; i <= 6; i++) {
            rerender({ startIndex: i, endIndex: i, highlightedIndex: 0 });
            // Row i + 2 is the far edge of the window this pass, so it is the
            // one request that can only have come from it.
            await waitFor(() => expect(asksFor(`broken-${i + 2}`)).toBe(1));
        }

        expect(asksFor("broken-0")).toBe(MAX_PREVIEW_ATTEMPTS);
    });
});
