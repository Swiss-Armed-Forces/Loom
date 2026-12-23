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

import type { GetFilePreviewResponse } from "@app/api/index";
import commonReducer from "@app/slices/commonSlice";
import searchReducer, {
    DEFAULT_FOLDER_VIEW_OPTIONS,
    fetchPreview,
    openFileTabThunk,
    setFolderViewOptions,
    setHighlightedFileId,
} from "@app/slices/searchSlice";
import type { SearchQuery } from "@features/common/utils/model";

import { FolderView } from "./FolderView";
import { ROOT_NODE } from "./folderViewState";

const {
    mockGetTreeSpine,
    mockOpenQuery,
    mockSearchByFilename,
    mockSearchTree,
    translate,
} = vi.hoisted(() => ({
    mockGetTreeSpine: vi.fn(),
    mockOpenQuery: vi.fn(),
    mockSearchByFilename: vi.fn(),
    mockSearchTree: vi.fn(),
    // One function for the whole run, because the view takes `t` as an effect
    // dependency: a fresh one per render would re-run the filter on its own.
    translate: (key: string) => key,
}));

vi.mock("@app/api/index", async (importOriginal) => ({
    ...(await importOriginal<typeof import("@app/api/index")>()),
    getTreeSpine: mockGetTreeSpine,
    openFilenameSearchQuery: mockOpenQuery,
    searchByFilename: mockSearchByFilename,
    searchTree: mockSearchTree,
}));

vi.mock("react-i18next", () => ({
    useTranslation: () => ({ t: translate }),
}));

// The spine is fetched from an effect and its result dereferenced without a
// guard, so a block that never highlights a file still needs an answer here:
// an unmocked call throws inside that effect rather than where it is missing.
beforeEach(() => {
    mockGetTreeSpine.mockResolvedValue({ nodes: [] });
});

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

    it("reloads from the root when the page size changes", async () => {
        // A reader who shortens a folder means the folder in front of them, so
        // the loaded tree is read again at the new size rather than left
        // standing until the next page is asked for.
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

        await waitFor(() => expect(mockSearchTree).toHaveBeenCalledTimes(2));
        expect(treeRequests()[1]).toEqual({
            nodePath: ROOT_NODE.id,
            after: undefined,
            page: {
                pageSize: 5,
                sortDirection: DEFAULT_FOLDER_VIEW_OPTIONS.sortDirection,
            },
        });
    });
});

/** Put a file in the cache with a path, which is all the panel reads of it.
 *
 *  The issue time rises with every seed, because the slice drops a preview
 *  older than the one an entry already holds: a re-seed moving a file's path
 *  would otherwise be discarded and the test would assert against the old
 *  one. */
let seedIssuedAt = 0;
const seedFile = (fileId: string, path: string) =>
    fetchPreview.fulfilled(
        {
            query: GLOBAL_FOLDER_QUERY,
            preview: { fileId, path } as GetFilePreviewResponse,
            fields: [],
            issuedAt: ++seedIssuedAt,
            authoritative: false,
        },
        "seed",
        { fileId },
    );

/** The paths the panel has asked for a spine for, in order. */
const spinePaths = () =>
    mockGetTreeSpine.mock.calls.map(([, fullPath]) => fullPath);

describe("the folder panel's selection", () => {
    beforeEach(() => {
        vi.clearAllMocks();
        mockSearchTree.mockResolvedValue({ nodes: [], nextPageCursor: null });
    });

    it("stays on the highlighted file when a File Detail tab comes to the front", async () => {
        // The panel and the result list have to agree on what is selected, so
        // the tree reads the highlight alone. Bringing a tab to the front says
        // only what that sidebar shows.
        const store = renderFolderView(GLOBAL_FOLDER_QUERY);

        act(() => {
            store.dispatch(seedFile("file-a", "//reports/a.txt"));
            store.dispatch(seedFile("file-b", "//invoices/b.txt"));
            store.dispatch(setHighlightedFileId("file-a"));
        });
        await waitFor(() => expect(spinePaths()).toEqual(["//reports/a.txt"]));

        // Through the thunk the rest of the app opens a tab with, so a step
        // added to it - moving the highlight, say - is a step this test sees.
        act(() => {
            void store.dispatch(openFileTabThunk({ fileId: "file-b" }));
        });

        expect(spinePaths()).toEqual(["//reports/a.txt"]);
    });

    it("moves to the row whose view-details button is clicked", async () => {
        // Two controls on one row, so they act on the same file: the row body
        // reveals it, and so does the button sitting in it.
        mockSearchTree.mockResolvedValue({
            nodes: [{ fullPath: "//reports/a.txt", fileId: "file-a" }],
            nextPageCursor: null,
        });
        const store = renderFolderView(GLOBAL_FOLDER_QUERY);

        fireEvent.click(
            await screen.findByRole("button", {
                name: "generalSearchView.viewDetails",
            }),
        );

        const state = store.getState().search;
        expect(state.highlightedFileId).toBe("file-a");
        expect(state.openFileTabs.map((tab) => tab.fileId)).toEqual(["file-a"]);
    });
});
