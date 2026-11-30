import { configureStore } from "@reduxjs/toolkit";
import {
    act,
    fireEvent,
    render,
    screen,
    waitFor,
} from "@testing-library/react";
import { Provider } from "react-redux";
import { beforeEach, describe, expect, it, vi } from "vitest";

import commonReducer from "@app/slices/commonSlice";
import searchReducer, {
    DEFAULT_FOLDER_VIEW_OPTIONS,
    setFolderViewOptions,
} from "@app/slices/searchSlice";
import type { SearchQuery } from "@features/common/utils/model";

import { FolderView } from "./FolderView";
import { ROOT_NODE } from "./folderViewState";

const { mockOpenQuery, mockSearchByFilename, mockSearchTree, translate } =
    vi.hoisted(() => ({
        mockOpenQuery: vi.fn(),
        mockSearchByFilename: vi.fn(),
        mockSearchTree: vi.fn(),
        // One function for the whole run, because the view takes `t` as an effect
        // dependency: a fresh one per render would re-run the filter on its own.
        translate: (key: string) => key,
    }));

vi.mock("@app/api/index", async (importOriginal) => ({
    ...(await importOriginal<typeof import("@app/api/index")>()),
    openFilenameSearchQuery: mockOpenQuery,
    searchByFilename: mockSearchByFilename,
    searchTree: mockSearchTree,
}));

vi.mock("react-i18next", () => ({
    useTranslation: () => ({ t: translate }),
}));

/** What the left sidebar's global folder panel runs on: every file, no snapshot. */
const GLOBAL_FOLDER_QUERY: SearchQuery = {
    id: null,
    query: "*",
    keepAlive: null,
    sortField: null,
    sortDirection: null,
    sortId: null,
    pageSize: null,
};

/** Renders the panel in a real store, which is what the view options travel
 *  through: the store comes back so a test can move one the way the popover
 *  does. */
const renderFolderView = (searchQuery: SearchQuery) => {
    const store = configureStore({
        reducer: { search: searchReducer, common: commonReducer },
    });
    render(
        <Provider store={store}>
            <FolderView searchQuery={searchQuery} />
        </Provider>,
    );
    return store;
};

/** The node path and the page options of every tree request made so far. */
const treeRequests = () =>
    mockSearchTree.mock.calls.map(([, nodePath, after, page]) => ({
        nodePath,
        after,
        page,
    }));

/** Type into the panel's own filter bar, which is where the text now lives. */
const typeFilter = (text: string) =>
    fireEvent.change(screen.getByLabelText("folderView.filterPlaceholder"), {
        target: { value: text },
    });

describe("the folder panel's filter", () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockSearchTree.mockResolvedValue({ nodes: [], nextPageCursor: null });
        mockSearchByFilename.mockResolvedValue({ nodes: [], nextCursor: null });
        mockOpenQuery.mockResolvedValue({
            queryId: "opened-pit",
            keepAlive: "5m",
        });
    });

    it("opens a snapshot for a query that carries none", async () => {
        renderFolderView(GLOBAL_FOLDER_QUERY);

        typeFilter("report");

        await waitFor(() =>
            expect(mockSearchByFilename).toHaveBeenCalledWith(
                // The keep-alive travels with it: every request resets the
                // snapshot's life to the one it carries.
                { ...GLOBAL_FOLDER_QUERY, id: "opened-pit", keepAlive: "5m" },
                "report",
            ),
        );
    });

    it("opens its own snapshot even when the query carries one", async () => {
        // The search's snapshot is the result list's, and nothing reopens it from
        // here: a filter run reading it has no way back once it has expired.
        const searchBoundQuery: SearchQuery = {
            ...GLOBAL_FOLDER_QUERY,
            query: "invoice",
            id: "pit-1",
            keepAlive: "30m",
        };

        renderFolderView(searchBoundQuery);

        typeFilter("report");

        await waitFor(() =>
            expect(mockSearchByFilename).toHaveBeenCalledWith(
                { ...searchBoundQuery, id: "opened-pit", keepAlive: "5m" },
                "report",
            ),
        );
    });

    it("opens a fresh snapshot per search rather than holding one", async () => {
        // The tree beside the list is read live, so a snapshot held across searches
        // would filter an index the panel no longer shows.
        renderFolderView(GLOBAL_FOLDER_QUERY);

        typeFilter("rep");
        await waitFor(() => expect(mockOpenQuery).toHaveBeenCalledTimes(1));

        typeFilter("report");
        await waitFor(() => expect(mockOpenQuery).toHaveBeenCalledTimes(2));
    });

    it("keeps the filter bar when a search matches nothing", async () => {
        // The bar is the only way back out of a filter that found nothing, so the
        // panel has to go on rendering it when it has no rows to show.
        renderFolderView(GLOBAL_FOLDER_QUERY);

        typeFilter("nothing-matches-this");

        await waitFor(() => expect(mockSearchByFilename).toHaveBeenCalled());
        expect(
            screen.getByLabelText("folderView.filterPlaceholder"),
        ).toBeInTheDocument();
    });
});

describe("the folder panel's view options", () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockSearchTree.mockResolvedValue({ nodes: [], nextPageCursor: null });
    });

    it("asks for the page its options describe", async () => {
        // A request that dropped these would leave the options doing nothing at
        // all, since they reach the backend and nothing else.
        renderFolderView(GLOBAL_FOLDER_QUERY);

        await waitFor(() => expect(mockSearchTree).toHaveBeenCalled());
        expect(treeRequests()).toEqual([
            {
                nodePath: ROOT_NODE.id,
                after: undefined,
                page: {
                    pageSize: DEFAULT_FOLDER_VIEW_OPTIONS.entriesPerFolder,
                    sortDirection: DEFAULT_FOLDER_VIEW_OPTIONS.sortDirection,
                },
            },
        ]);
    });

    it("reloads from the root when the sort direction flips", async () => {
        // Pages fetched in the two directions cannot be merged, so the loaded
        // tree has to be dropped rather than appended to.
        const store = renderFolderView(GLOBAL_FOLDER_QUERY);
        await waitFor(() => expect(mockSearchTree).toHaveBeenCalledTimes(1));

        act(() => {
            store.dispatch(
                setFolderViewOptions({
                    ...DEFAULT_FOLDER_VIEW_OPTIONS,
                    sortDirection: "desc",
                }),
            );
        });

        await waitFor(() => expect(mockSearchTree).toHaveBeenCalledTimes(2));
        expect(treeRequests()[1]).toEqual({
            nodePath: ROOT_NODE.id,
            after: undefined,
            page: {
                pageSize: DEFAULT_FOLDER_VIEW_OPTIONS.entriesPerFolder,
                sortDirection: "desc",
            },
        });
    });

    it("drops a page that was already in flight when the direction flipped", async () => {
        // The root's own CHILDREN_ADDED always finds its parent in the rebuilt
        // tree, so without a fence the ascending page lands in it and the
        // descending one is merged on top - two orders in one list, under
        // whichever cursor answered last.
        let answerStaleRequest: (page: unknown) => void = () => {};
        mockSearchTree.mockReturnValueOnce(
            new Promise((resolve) => {
                answerStaleRequest = resolve;
            }),
        );
        const store = renderFolderView(GLOBAL_FOLDER_QUERY);
        await waitFor(() => expect(mockSearchTree).toHaveBeenCalledTimes(1));

        mockSearchTree.mockResolvedValue({
            nodes: [{ fullPath: "//descending", fileCount: 1 }],
            nextPageCursor: null,
        });
        act(() => {
            store.dispatch(
                setFolderViewOptions({
                    ...DEFAULT_FOLDER_VIEW_OPTIONS,
                    sortDirection: "desc",
                }),
            );
        });
        await waitFor(() =>
            expect(screen.getByText("descending")).toBeInTheDocument(),
        );

        await act(async () => {
            answerStaleRequest({
                nodes: [{ fullPath: "//ascending", fileCount: 1 }],
                nextPageCursor: "//ascending",
            });
        });

        expect(screen.queryByText("ascending")).toBeNull();
        expect(screen.getByText("descending")).toBeInTheDocument();
    });

    it("keeps the loaded tree when only the page size changes", async () => {
        // The cursor is a bucket key rather than an offset, so pages of
        // different sizes stitch together and the new size costs no reload.
        const store = renderFolderView(GLOBAL_FOLDER_QUERY);
        await waitFor(() => expect(mockSearchTree).toHaveBeenCalledTimes(1));

        act(() => {
            store.dispatch(
                setFolderViewOptions({
                    ...DEFAULT_FOLDER_VIEW_OPTIONS,
                    entriesPerFolder: 5,
                }),
            );
        });

        // A reset would fetch in the effect pass the dispatch itself triggers,
        // so flushing that pass is enough to catch one.
        await act(async () => {});
        expect(mockSearchTree).toHaveBeenCalledTimes(1);
    });
});
