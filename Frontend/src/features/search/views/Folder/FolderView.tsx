import { MoreHoriz } from "@mui/icons-material";
import {
    Box,
    BoxProps,
    CircularProgress,
    List,
    ListItemButton,
    ListItemText,
    Skeleton,
    Stack,
    Typography,
    styled,
} from "@mui/material";
import { SimpleTreeView, useSimpleTreeViewApiRef } from "@mui/x-tree-view";
import {
    Dispatch,
    useCallback,
    useEffect,
    useReducer,
    useRef,
    useState,
} from "react";
import { useTranslation } from "react-i18next";
import { useDispatch } from "react-redux";
import { toast } from "react-toastify";

import type { SearchAfterCursor, TreeNodeModel } from "@app/api/index";
import {
    getTreeSpine,
    openFilenameSearchQuery,
    ResponseError,
    searchByFilename,
    searchTree,
    type TreePageOptions,
} from "@app/api/index";
import {
    subscribeChannel,
    unsubscribeChannel,
} from "@app/channelSubscriptions";
import { useAppSelector } from "@app/hooks";
import {
    selectIsLoading,
    startLoadingIndicator,
    stopLoadingIndicator,
} from "@app/slices/commonSlice";
import {
    selectFiles,
    selectFilteredFolderViewOptions,
    selectFolderViewOptions,
    selectHighlightedFileId,
    selectQuery,
    selectWebSocketPubSubMessage,
    revealFileThunk,
    setFilteredFolderViewExpandedNodes,
    setFolderViewExpandedNodes,
} from "@app/slices/searchSlice";
import { AppDispatch, store } from "@app/store";
import { PitBoundSearchQuery, SearchQuery } from "@features/common/utils/model";
import { FileAvatar } from "@features/search/components/FileCardHeader/FileAvatar";
import { FilterBar } from "@features/search/components/FilterBar/FilterBar";

import { isWithinExtractionLimit, shouldLoadChildrenOf } from "./depthLimits";
import { FolderViewNode } from "./FolderTreeItem";
import styles from "./FolderView.module.css";
import { folderViewReducer } from "./folderViewReducer";
import {
    FolderTree,
    FolderViewAction,
    FolderViewActionType,
    FolderViewExpansionKey,
    ROOT_NODE,
    ROW_AVATAR_SIZE_PX,
    PATH_SEPARATOR,
} from "./folderViewState";
import {
    cloneTree,
    findAncestorNodeIds,
    findNodeByFileId,
    findTreeNode,
} from "./util";

const View = styled(Box)<BoxProps>(() => ({
    width: "100%",
    padding: "1rem",
}));

const LoadingIndicator = () => (
    <div className={styles.skeletonLoadingContainer}>
        <Skeleton variant="text" />
        <Skeleton variant="text" />
        <Skeleton variant="text" />
        <Skeleton variant="text" />
    </div>
);

const loadChildren = async (
    parent: FolderTree | null,
    searchQuery: SearchQuery,
    parentPath: string,
    folderDispatch: Dispatch<FolderViewAction>,
    page: TreePageOptions,
    depth = 2,
) => {
    let childNodes: FolderTree[];
    if (!parent?.children) {
        folderDispatch({
            type: FolderViewActionType.CHILDREN_LOAD_STARTED,
            parentPath,
        });
        try {
            const result = await searchTree(
                { ...searchQuery, id: null },
                parentPath,
                undefined,
                page,
            );
            folderDispatch({
                type: FolderViewActionType.CHILDREN_ADDED,
                children: result.nodes,
                parentPath,
                nextPageCursor: result.nextPageCursor ?? null,
                rootStats: result.rootStats ?? undefined,
            });
            childNodes = result.nodes.map((node) => ({
                id: node.fullPath,
                label: node.fullPath.split(PATH_SEPARATOR).at(-1),
            }));
        } finally {
            folderDispatch({
                type: FolderViewActionType.CHILDREN_LOAD_FINISHED,
                parentPath,
            });
        }
    } else {
        childNodes = Object.values(parent.children);
    }

    if (depth > 1) {
        await Promise.all(
            childNodes.map(async (child) => {
                await loadChildren(
                    child,
                    searchQuery,
                    child.id,
                    folderDispatch,
                    page,
                    depth - 1,
                );
            }),
        );
    }
};

/**
 * The query one filter run's pages are read against.
 *
 * `search_by_filename` resumes from literal sort values, which only mean what they
 * meant inside the snapshot that produced them, so a run holds one point-in-time
 * across its pages — and across its own pages only.
 *
 * Every run opens one of its own, in both panels, the one scoped to the current
 * search included. A tree is read with no point-in-time at all — `loadChildren`
 * drops it — so a filter list bound to a snapshot held elsewhere would answer for an
 * index the tree beside it no longer shows, and would have no way back once that
 * snapshot expired.
 */
const openFilterRun = async (
    query: SearchQuery,
): Promise<PitBoundSearchQuery> => {
    const opened = await openFilenameSearchQuery();
    // The keep-alive travels with the query because every request resets the
    // snapshot's remaining life to the one it carries, and the API's default is ten
    // seconds — a second page sent without it would cut this run's snapshot short.
    return { ...query, id: opened.queryId, keepAlive: opened.keepAlive };
};

interface FolderViewProps {
    searchQuery?: SearchQuery;
    /** Tour anchor for this panel's filter bar, when a tour step points at it. */
    filterTour?: string;
    persistExpansion?: boolean;
    expansionKey?: FolderViewExpansionKey;
    refreshKey?: string | null;
}

export const FolderView = ({
    searchQuery: queryOverride,
    filterTour,
    persistExpansion,
    expansionKey = "global",
    refreshKey,
}: FolderViewProps) => {
    const { t } = useTranslation();
    const reduxSearchQuery = useAppSelector(selectQuery);
    const searchQuery = queryOverride ?? reduxSearchQuery;
    const isLoading = useAppSelector(selectIsLoading);
    // The highlighted file, and not the File Detail sidebar's tab: the tree
    // marks the same file the result list marks, so the two panels never
    // disagree about what is selected. Bringing a file tab to the front says
    // only what that sidebar shows.
    const focusedFileId = useAppSelector(selectHighlightedFileId);
    const files = useAppSelector(selectFiles);
    const focusedFilePath = focusedFileId
        ? (files[focusedFileId]?.preview?.path ?? null)
        : null;

    const webSocketPubSubMessage = useAppSelector(selectWebSocketPubSubMessage);

    const dispatch = useDispatch<AppDispatch>();
    const treeApiRef = useSimpleTreeViewApiRef();
    const [folderState, folderDispatch] = useReducer(folderViewReducer, {
        tree: cloneTree(ROOT_NODE),
        expandedNodes: [],
        fileIds: new Set<string>(),
    });
    const folderStateRef = useRef(folderState);
    folderStateRef.current = folderState;
    const searchQueryRef = useRef(searchQuery);
    searchQueryRef.current = searchQuery;
    // Tracks only nodes the user explicitly expanded/collapsed. Auto-expanded
    // ancestors (from the highlight moving) are not stored here so they are
    // discarded when the focused file changes.
    // Initialised from the Redux-persisted value so expansion survives
    // sidebar panel switches and page reloads.
    const [userExpandedNodes, setUserExpandedNodes] = useState<string[]>(() => {
        if (persistExpansion === false) return [];
        return expansionKey === "filtered"
            ? store.getState().search.filteredFolderViewExpandedNodes
            : store.getState().search.folderViewExpandedNodes;
    });
    const userExpandedNodesRef = useRef(userExpandedNodes);
    userExpandedNodesRef.current = userExpandedNodes;
    // Query seen on the previous render. Tracks both id and query string so we
    // can distinguish a genuine new search from a pure ID-only change (keep-alive
    // renewal, React strict-mode double-mount) that carries the same results.
    const prevQueryRef = useRef<string | undefined>(searchQuery?.id);
    // Whether the initial auto-expand has been synced into userExpandedNodes.
    // After the first tree load, initial auto-expanded nodes are promoted into
    // the user snapshot so that WebSocket refreshes (which re-trigger the
    // auto-expand effect) never collapse them.
    const initialExpandSynced = useRef(false);
    // Tracks the last focusedFileId that was successfully scrolled into view.
    // Prevents re-scrolling on every expand/collapse when the highlight hasn't changed.
    const lastScrolledFileId = useRef<string | null>(null);
    // Tracks which fileIds the FolderView has subscribed to for WS updates so
    // that we can diff on tree changes and unsubscribe cleanly on reset.
    const subscribedTreeFileIds = useRef(new Set<string>());
    const filesRef = useRef(files);
    filesRef.current = files;

    // The two panels hold their own limits, keyed by the same discriminator the
    // expansion state already uses. Read through the store rather than once at
    // mount, so changing a limit redraws instead of waiting for a remount.
    const globalLimits = useAppSelector(selectFolderViewOptions);
    const filteredLimits = useAppSelector(selectFilteredFolderViewOptions);
    const limits = expansionKey === "filtered" ? filteredLimits : globalLimits;
    const limitsRef = useRef(limits);
    limitsRef.current = limits;

    // What every tree request this panel makes asks for. Held in a ref beside
    // the search query, for the same reason: the callbacks that fetch pages are
    // memoised, and a page fetched from a stale copy would not be the page the
    // options on screen describe.
    const treePage: TreePageOptions = {
        pageSize: limits.entriesPerFolder,
        sortDirection: limits.sortDirection,
    };
    const treePageRef = useRef(treePage);
    treePageRef.current = treePage;

    // Which tree the pages now in flight belong to. `resetTree` moves it on, and
    // a response carrying an older one is dropped instead of dispatched.
    const treeGeneration = useRef(0);
    // The dispatch one fetch is allowed to make, captured when it starts.
    const dispatchForThisTree = useCallback((): Dispatch<FolderViewAction> => {
        const generation = treeGeneration.current;
        return (action) => {
            if (generation !== treeGeneration.current) return;
            folderDispatch(action);
        };
    }, [folderDispatch]);

    useEffect(() => {
        if (initialExpandSynced.current) return;
        if (folderState.expandedNodes.length === 0) return;

        initialExpandSynced.current = true;

        // Merge auto-expanded nodes with any nodes restored from localStorage so
        // that the persisted expansion is not overwritten by the initial auto-expand.
        const merged = Array.from(
            new Set([...userExpandedNodes, ...folderState.expandedNodes]),
        );
        setUserExpandedNodes(merged);
        folderDispatch({
            type: FolderViewActionType.EXPANDED_NODES_CHANGED,
            expandedNodes: merged,
        });
    }, [folderState.expandedNodes, userExpandedNodes, folderDispatch]);

    // After the initial-expand sync, cascade-load children for any expanded
    // node that is in the tree but hasn't had its children fetched yet.
    // Re-runs each time the tree or expandedNodes changes so deeper levels are
    // loaded progressively as each parent's CHILDREN_ADDED action arrives,
    // restoring the full multi-level expansion state after F5.
    useEffect(() => {
        if (!initialExpandSynced.current || !searchQueryRef.current) return;
        folderState.expandedNodes.forEach((nodeId) => {
            const node = findTreeNode(folderState.tree, nodeId);
            if (node && !node.children && !node.loading) {
                // A generation the limits hide is not worth a request. On a
                // deep corpus this is the cascade's whole tail.
                if (!shouldLoadChildrenOf(folderState.tree, node, limits)) {
                    return;
                }
                loadChildren(
                    node,
                    searchQueryRef.current!,
                    nodeId,
                    dispatchForThisTree(),
                    treePageRef.current,
                    1,
                ).catch(() => {});
            }
        });
    }, [
        folderState.tree,
        folderState.expandedNodes,
        dispatchForThisTree,
        limits,
    ]);

    // Persist user-driven expansion to Redux (→ localStorage via middleware)
    // so the state survives sidebar panel switches and page reloads.
    // Skipped when persistExpansion is false (e.g. right-panel scoped view).
    useEffect(() => {
        if (persistExpansion === false) return;
        dispatch(
            expansionKey === "filtered"
                ? setFilteredFolderViewExpandedNodes(userExpandedNodes)
                : setFolderViewExpandedNodes(userExpandedNodes),
        );
    }, [userExpandedNodes, dispatch, persistExpansion, expansionKey]);

    // Maintain WS subscriptions for all file nodes currently loaded in the
    // tree. This ensures fileUpdate messages arrive even when those files are
    // not visible as result cards and no detail tab is open for them.
    useEffect(() => {
        const currentFileIds = folderState.fileIds;
        const subscribedIds = subscribedTreeFileIds.current;

        currentFileIds.forEach((fileId) => {
            if (!subscribedIds.has(fileId)) {
                subscribeChannel(fileId, dispatch);
                subscribedIds.add(fileId);
            }
        });

        subscribedIds.forEach((fileId) => {
            if (!currentFileIds.has(fileId)) {
                unsubscribeChannel(fileId, dispatch);
                subscribedIds.delete(fileId);
            }
        });
    }, [folderState.fileIds, dispatch]);

    // Unsubscribe all channels on unmount only and reset the initial-expand flag
    // so that when the component remounts (e.g. user switches panel and back)
    // the localStorage-restoration sync runs again.
    useEffect(() => {
        const subscribedIds = subscribedTreeFileIds.current;
        return () => {
            subscribedIds.forEach((fileId) =>
                unsubscribeChannel(fileId, dispatch),
            );
            subscribedIds.clear();
            initialExpandSynced.current = false;
        };
    }, []); // eslint-disable-line react-hooks/exhaustive-deps

    const handleExpandedItemsChange = (
        _: React.SyntheticEvent | null,
        nodeIds: string[],
    ) => {
        // Compute what the user toggled by diffing against the current display
        // state, then apply only that delta to the user snapshot.
        const collapsed = folderState.expandedNodes.filter(
            (id) => !nodeIds.includes(id),
        );
        const added = nodeIds.filter(
            (id) => !folderState.expandedNodes.includes(id),
        );
        setUserExpandedNodes((prev) => {
            if (added.length > 0) return [...prev, ...added];
            if (collapsed.length > 0)
                return prev.filter((id) => !collapsed.includes(id));
            return prev;
        });
        folderDispatch({
            type: FolderViewActionType.EXPANDED_NODES_CHANGED,
            expandedNodes: nodeIds,
        });

        // Load children for newly expanded nodes that have not been fetched yet.
        // This handles the case where the user clicks the expand arrow directly
        // (which fires this handler but not onItemClick).
        if (searchQueryRef.current) {
            added.forEach((id) => {
                const node = findTreeNode(folderStateRef.current.tree, id);
                if (!node || node.children || node.loading) return;
                if (
                    !shouldLoadChildrenOf(
                        folderStateRef.current.tree,
                        node,
                        limitsRef.current,
                    )
                ) {
                    return;
                }
                loadChildren(
                    node,
                    searchQueryRef.current!,
                    id,
                    dispatchForThisTree(),
                    treePageRef.current,
                    1,
                ).catch((err) => {
                    toast.error(
                        "Cannot load tree search results. Error: " +
                            (err &&
                            typeof err === "object" &&
                            "detail" in err &&
                            err.detail
                                ? err.detail
                                : err),
                    );
                });
            });
        }
    };

    const handleFileClick = useCallback(
        (fileId: string) => {
            dispatch(revealFileThunk({ fileId }));
        },
        [dispatch],
    );

    const handleItemClick = (path: string) => {
        const node = findTreeNode(folderState.tree, path);
        if (!node) return;

        // If this node has a fileId, navigate to it in the results panel
        if (node.fileId) {
            handleFileClick(node.fileId);
        }
    };

    // Refresh the given file and all its ancestors in the tree using the spine
    // endpoint, which returns the file node plus every ancestor directory with
    // up-to-date counts in a single round-trip. This works regardless of which
    // pagination page the file or any ancestor directory is on.
    // Returns a cleanup function that cancels any in-flight dispatch.
    // Reads tree and searchQuery via refs so the callback identity is stable.
    const reloadAncestors = useCallback(
        (fileId: string) => {
            const searchQuery = searchQueryRef.current;
            if (!searchQuery) return undefined;

            // Resolve the file's full path — from the in-memory tree first,
            // then fall back to the Redux preview store (set when a detail tab
            // has been opened for the file).
            const filePath =
                findNodeByFileId(folderStateRef.current.tree, fileId)?.id ??
                filesRef.current[fileId]?.preview?.path;

            if (!filePath) return undefined;

            let cancelled = false;
            void getTreeSpine({ ...searchQuery, id: null }, filePath)
                .then((result) => {
                    if (cancelled || result.nodes.length === 0) return;
                    folderDispatch({
                        type: FolderViewActionType.SPINE_NODES_MERGED,
                        nodes: result.nodes,
                        rootStats: result.rootStats ?? undefined,
                    });
                })
                .catch((err) => {
                    if (cancelled) return;
                    toast.error(
                        "Cannot refresh folder tree after file update. Error: " +
                            (err &&
                            typeof err === "object" &&
                            "detail" in err &&
                            err.detail
                                ? err.detail
                                : err),
                    );
                });
            return () => {
                cancelled = true;
            };
        },
        [folderDispatch],
    );

    // On fileUpdate, reload ancestor paths of the changed file so counts stay fresh.
    // FolderView subscribes to all tree fileIds above, so the message arrives
    // regardless of whether the result card is in view or a tab is open.
    useEffect(() => {
        if (!webSocketPubSubMessage) return;
        const msg = webSocketPubSubMessage.message;
        if (msg.type !== "fileUpdate") return;
        const { fileId } = msg as { type: string; fileId: string };
        return reloadAncestors(fileId);
    }, [webSocketPubSubMessage, reloadAncestors]);

    useEffect(() => {
        if (!focusedFileId || !searchQuery) return;

        // If the node is already in the tree, expand all its ancestors.
        // Use ref to avoid re-running on every tree update — the effect only
        // needs to re-run when focusedFileId, focusedFilePath, or searchQuery change.
        const ancestors = findAncestorNodeIds(
            folderStateRef.current.tree,
            focusedFileId,
        );
        if (ancestors !== null) {
            const newExpanded = Array.from(
                new Set([...userExpandedNodesRef.current, ...ancestors]),
            );
            folderDispatch({
                type: FolderViewActionType.EXPANDED_NODES_CHANGED,
                expandedNodes: newExpanded,
            });
            return;
        }

        // Node not yet in tree — call the spine endpoint to get all ancestor
        // nodes in one round-trip, then eagerly load full siblings for each
        // ancestor in parallel so the user sees complete folder contents.
        if (!focusedFilePath) return;

        // The focus moving leaves the tree it was fetched for standing, so
        // `dispatchForThisTree` lets these responses through. Two focused
        // files in a row therefore race, and `EXPANDED_NODES_CHANGED`
        // replaces the expanded set rather than merging into it - the loser
        // landing last would collapse the winner's ancestors.
        let cancelled = false;
        const dispatchSpine = dispatchForThisTree();
        getTreeSpine(searchQuery, focusedFilePath)
            .then((result) => {
                if (cancelled || result.nodes.length === 0) return;
                dispatchSpine({
                    type: FolderViewActionType.SPINE_NODES_MERGED,
                    nodes: result.nodes,
                    rootStats: result.rootStats ?? undefined,
                });
                // Expand all ancestors (spine nodes excluding the leaf file).
                const ancestorPaths = result.nodes
                    .slice(0, -1)
                    .map((n) => String(n.fullPath));
                dispatchSpine({
                    type: FolderViewActionType.EXPANDED_NODES_CHANGED,
                    expandedNodes: Array.from(
                        new Set([
                            ...userExpandedNodesRef.current,
                            ...ancestorPaths,
                        ]),
                    ),
                });
                // Eagerly load full siblings for each spine ancestor so the
                // user sees complete folder contents, not a sparse skeleton.
                ancestorPaths.forEach((path) => {
                    searchTree(
                        { ...searchQuery, id: null },
                        path,
                        undefined,
                        treePageRef.current,
                    )
                        .then((children) => {
                            if (cancelled) return;
                            dispatchSpine({
                                type: FolderViewActionType.CHILDREN_ADDED,
                                children: children.nodes,
                                parentPath: path,
                                nextPageCursor: children.nextPageCursor ?? null,
                                rootStats: children.rootStats ?? undefined,
                            });
                        })
                        .catch(() => {
                            // Non-fatal: spine path is already visible.
                        });
                });
            })
            .catch(() => {
                if (cancelled) return;
                toast.error("Cannot locate file in folder tree.");
            });
        return () => {
            cancelled = true;
        };
    }, [focusedFileId, focusedFilePath, searchQuery, dispatchForThisTree]);

    // Drop the loaded tree so the next render fetches it again from the root.
    // Bumping the generation is what makes that a reset rather than a merge: the
    // requests already in flight were sent under the query and the sort
    // direction this discards, and `CHILDREN_ADDED` for the root path always
    // finds its parent in the rebuilt tree, so a stale page would land in it -
    // ascending rows followed by descending ones, under whichever cursor
    // answered last. A stale `CHILDREN_LOAD_FINISHED` would also clear the
    // loading flag the fresh request has just set.
    const resetTree = useCallback(() => {
        treeGeneration.current += 1;
        folderDispatch({ type: FolderViewActionType.QUERY_CHANGED });
        initialExpandSynced.current = false;
        subscribedTreeFileIds.current.forEach((fileId) =>
            unsubscribeChannel(fileId, dispatch),
        );
        subscribedTreeFileIds.current.clear();
    }, [folderDispatch, dispatch]);

    useEffect(() => {
        const prevId = prevQueryRef.current;
        prevQueryRef.current = searchQuery?.id;

        // Skip on the initial render and when the first query loads from the
        // URL so the restored expansion from localStorage is not cleared.
        // Only reset when the search query changes from one known ID to another.
        if (searchQuery?.id === prevId || prevId === undefined) return;

        resetTree();
    }, [searchQuery?.id, resetTree]);

    // When a caller-supplied refreshKey changes (e.g. global folder view
    // reacting to a new user search), reset the tree so it re-fetches fresh data.
    const prevRefreshKeyRef = useRef<string | null | undefined>(refreshKey);
    useEffect(() => {
        const prev = prevRefreshKeyRef.current;
        prevRefreshKeyRef.current = refreshKey;
        if (prev === refreshKey) return;
        // Skip the initial mount — the tree will be loaded by the main effect.
        if (prev === undefined) return;

        resetTree();
    }, [refreshKey, resetTree]);

    // What a page holds is decided when that page is fetched, so changing
    // either half of it discards the loaded tree and reads it again rather
    // than appending to it. For the sort direction that is the only correct
    // answer — pages fetched in one direction cannot be merged with pages
    // fetched in the other. For the page size it is what the control promises:
    // a reader who shortens a folder means the folder in front of them, not
    // the next one they open. Expansion survives the reset, restored from
    // `userExpandedNodes` as the fresh tree arrives, so the folders left open
    // come back open at the new size.
    const prevSortDirectionRef = useRef(limits.sortDirection);
    const prevEntriesPerFolderRef = useRef(limits.entriesPerFolder);
    useEffect(() => {
        if (
            prevSortDirectionRef.current === limits.sortDirection &&
            prevEntriesPerFolderRef.current === limits.entriesPerFolder
        ) {
            return;
        }
        prevSortDirectionRef.current = limits.sortDirection;
        prevEntriesPerFolderRef.current = limits.entriesPerFolder;
        resetTree();
    }, [limits.sortDirection, limits.entriesPerFolder, resetTree]);

    const handleLoadMore = useCallback(
        async (nodeId: string) => {
            const node = findTreeNode(folderStateRef.current.tree, nodeId);
            if (!node?.nextPageCursor || !searchQueryRef.current) return;
            const dispatchPage = dispatchForThisTree();
            try {
                const result = await searchTree(
                    { ...searchQueryRef.current, id: null },
                    nodeId,
                    node.nextPageCursor,
                    treePageRef.current,
                );
                dispatchPage({
                    type: FolderViewActionType.CHILDREN_ADDED,
                    children: result.nodes,
                    parentPath: nodeId,
                    nextPageCursor: result.nextPageCursor ?? null,
                    rootStats: result.rootStats ?? undefined,
                });
            } catch (err) {
                toast.error(
                    "Cannot load more folder items. Error: " +
                        (err &&
                        typeof err === "object" &&
                        "detail" in err &&
                        (err as { detail: unknown }).detail
                            ? (err as { detail: unknown }).detail
                            : err),
                );
            }
        },
        [dispatchForThisTree],
    );

    // Scroll the highlighted file's tree node into view when the highlight changes.
    // Keeps `folderState.expandedNodes` in deps so it retries after auto-expansion
    // makes the DOM element available, but the ref guard prevents re-scrolling on
    // manual expand/collapse when the highlighted file has not changed.
    useEffect(() => {
        if (!focusedFilePath || !treeApiRef.current) return;
        if (focusedFileId === lastScrolledFileId.current) return;
        const element = treeApiRef.current?.getItemDOMElement(focusedFilePath);
        if (element) {
            element.scrollIntoView({
                behavior: "instant",
                block: "nearest",
            });
            lastScrolledFileId.current = focusedFileId ?? null;
        }
    }, [focusedFileId, focusedFilePath, folderState.expandedNodes, treeApiRef]);

    useEffect(() => {
        if (!searchQuery?.query?.trim()) {
            // Mirror the stats view guard: clear the tree when the query is
            // empty. Only dispatch if the tree still has data to avoid a loop
            // (after QUERY_CHANGED, children is undefined so we skip).
            if (folderState.tree.children !== undefined) {
                folderDispatch({ type: FolderViewActionType.QUERY_CHANGED });
            }
            return;
        }

        // Only need to load the root once
        if (folderState.tree.children || folderState.tree.loading) {
            return;
        }

        dispatch(startLoadingIndicator());
        const dispatchRoot = dispatchForThisTree();
        loadChildren(
            folderState.tree,
            searchQuery,
            ROOT_NODE.id,
            dispatchRoot,
            treePageRef.current,
            1,
        )
            .catch((err) => {
                toast.error(
                    "Cannot load tree search results. Error: " +
                        (err &&
                        typeof err === "object" &&
                        "detail" in err &&
                        err.detail
                            ? err.detail
                            : err),
                );
                dispatchRoot({ type: FolderViewActionType.QUERY_CHANGED });
            })
            .finally(() => {
                dispatch(stopLoadingIndicator());
                dispatchRoot({
                    type: FolderViewActionType.INITIAL_DATA_LOADED,
                });
            });
    }, [
        searchQuery,
        searchQuery?.query,
        folderState,
        folderDispatch,
        dispatchForThisTree,
        dispatch,
    ]);

    // The panel owns what it filters by: nothing above it can say what a folder
    // filter means, and no other panel's filter survives a switch to this one.
    const [filter, setFilter] = useState("");
    const [filterResults, setFilterResults] = useState<TreeNodeModel[]>([]);
    const [filterLoading, setFilterLoading] = useState(false);
    const [filterLoadingMore, setFilterLoadingMore] = useState(false);
    const [filterNextPageCursor, setFilterNextPageCursor] =
        useState<SearchAfterCursor | null>(null);

    // The query the pages of the current filter run are read against, which is not
    // the one the panel browses: see openFilterRun.
    const [filterRunQuery, setFilterRunQuery] =
        useState<PitBoundSearchQuery | null>(null);

    useEffect(() => {
        if (!filter || !searchQuery) {
            setFilterResults([]);
            setFilterNextPageCursor(null);
            setFilterRunQuery(null);
            return;
        }
        let cancelled = false;
        const timer = setTimeout(() => {
            setFilterLoading(true);
            openFilterRun(searchQuery)
                .then(async (runQuery) => {
                    if (cancelled) return;
                    setFilterRunQuery(runQuery);
                    const result = await searchByFilename(runQuery, filter);
                    if (cancelled) return;
                    setFilterNextPageCursor(result.nextCursor ?? null);
                    setFilterResults(
                        result.nodes.filter((n) => n.fileId !== undefined),
                    );
                })
                .catch(() => {
                    if (!cancelled)
                        toast.error(t("folderView.filterLoadError"));
                })
                .finally(() => {
                    if (!cancelled) setFilterLoading(false);
                });
        }, 300);
        return () => {
            cancelled = true;
            clearTimeout(timer);
        };
    }, [filter, searchQuery, t]);

    const handleFilterLoadMore = useCallback(() => {
        if (!filterNextPageCursor || !filterRunQuery || !filter) return;
        setFilterLoadingMore(true);
        searchByFilename(filterRunQuery, filter, filterNextPageCursor)
            .then((result) => {
                setFilterNextPageCursor(result.nextCursor ?? null);
                setFilterResults((prev) => [
                    ...prev,
                    ...result.nodes.filter((n) => n.fileId !== undefined),
                ]);
            })
            .catch((error: unknown) => {
                // Drop the cursor either way: the backend rejects one it did not
                // mint — a cursor held across a deploy, for instance — so keeping it
                // would make every further click fail the same way.
                setFilterNextPageCursor(null);
                // 409 is the snapshot this run was reading having expired. A fresh
                // one cannot resume it, because the cursor's sort values mean
                // nothing inside it, so the remaining pages are reachable only by
                // running the filter again; the list already on screen stays.
                if (
                    error instanceof ResponseError &&
                    error.response.status === 409
                ) {
                    toast.info(t("folderView.filterExpired"));
                    return;
                }
                toast.error(t("folderView.filterLoadMoreError"));
            })
            .finally(() => setFilterLoadingMore(false));
    }, [filterNextPageCursor, filterRunQuery, filter, t]);

    const renderBody = () => {
        if (isLoading && !folderState.tree.children)
            return <LoadingIndicator />;
        if (!Object.keys(folderState.tree.children ?? {}).length) return null;

        if (filter) {
            if (filterLoading) return <LoadingIndicator />;
            // A flat list has no ancestors to count, so the nesting level travels
            // with each row from the backend. The folder limit has no meaning here:
            // this is a list, not a tree.
            const visibleFilterResults = filterResults.filter((node) =>
                isWithinExtractionLimit(node.recursionDepth, limits),
            );
            // A page whose every row was extracted leaves nothing to show, but the
            // next page may still hold matches — so keep "Load more" reachable.
            if (visibleFilterResults.length === 0 && !filterNextPageCursor) {
                return null;
            }
            return (
                <>
                    <List dense disablePadding>
                        {visibleFilterResults.map((node) => {
                            const label =
                                node.fullPath.split(PATH_SEPARATOR).at(-1) ??
                                node.fullPath;
                            const fileId = node.fileId;
                            return (
                                <ListItemButton
                                    key={node.fullPath}
                                    onClick={() => {
                                        if (!fileId) return;
                                        handleFileClick(fileId);
                                    }}
                                    title={node.fullPath}
                                    selected={fileId === focusedFileId}
                                    sx={{
                                        "&.Mui-selected": {
                                            borderLeft: "2px solid",
                                            borderColor: "primary.main",
                                            borderRadius: "0 4px 4px 0",
                                            bgcolor: "primary.main",
                                            color: "primary.contrastText",
                                        },
                                        "&.Mui-selected:hover": {
                                            bgcolor: "primary.dark",
                                        },
                                    }}
                                >
                                    <ListItemText
                                        primary={
                                            <Stack
                                                direction="row"
                                                spacing={0.5}
                                                sx={{ alignItems: "center" }}
                                            >
                                                <FileAvatar
                                                    mimeType={node.mimeType}
                                                    mimeTypeGroup={
                                                        node.mimeTypeGroup
                                                    }
                                                    size={ROW_AVATAR_SIZE_PX}
                                                />
                                                <Typography
                                                    noWrap
                                                    variant="body2"
                                                    component="span"
                                                    sx={{
                                                        ...(node.isUnseen && {
                                                            fontWeight: "bold",
                                                        }),
                                                        ...(node.isFlagged && {
                                                            color: "error.main",
                                                        }),
                                                    }}
                                                >
                                                    {label}
                                                </Typography>
                                            </Stack>
                                        }
                                        secondary={node.fullPath}
                                        slotProps={{
                                            primary: { component: "div" },
                                            secondary: {
                                                noWrap: true,
                                                sx: { fontSize: "0.65rem" },
                                            },
                                        }}
                                    />
                                </ListItemButton>
                            );
                        })}
                    </List>
                    {filterNextPageCursor && (
                        <ListItemButton
                            onClick={handleFilterLoadMore}
                            disabled={filterLoadingMore}
                            dense
                        >
                            <Stack
                                direction="row"
                                spacing={0.5}
                                sx={{ alignItems: "center", opacity: 0.7 }}
                            >
                                {filterLoadingMore ? (
                                    <CircularProgress size="0.9rem" />
                                ) : (
                                    <MoreHoriz sx={{ fontSize: "0.9rem" }} />
                                )}
                                <Typography
                                    variant="caption"
                                    sx={{ fontStyle: "italic" }}
                                >
                                    {t("folderView.loadMore")}
                                </Typography>
                            </Stack>
                        </ListItemButton>
                    )}
                </>
            );
        }

        return (
            <View>
                <div className={styles.treeView}>
                    <SimpleTreeView
                        apiRef={treeApiRef}
                        expandedItems={folderState.expandedNodes}
                        onExpandedItemsChange={handleExpandedItemsChange}
                        expansionTrigger="content"
                        onItemClick={(_event, itemId) => {
                            handleItemClick(itemId);
                        }}
                        sx={{
                            "& .MuiTreeItem-iconContainer": {
                                borderRadius: "50%",
                                transition:
                                    "transform 0.2s ease, opacity 0.2s ease",
                                "&:hover": {
                                    bgcolor: "action.hover",
                                    transform: "scale(1.1)",
                                    opacity: 0.8,
                                },
                            },
                            "& .MuiTreeItem-groupTransition": {
                                position: "relative",
                                "&::before": {
                                    content: '""',
                                    position: "absolute",
                                    left: "calc(8px + var(--TreeView-itemChildrenIndentation, 12px) * var(--TreeView-itemDepth, 0))",
                                    top: 0,
                                    bottom: 0,
                                    borderLeft: "1px solid",
                                    borderColor: "divider",
                                    pointerEvents: "none",
                                    zIndex: 1,
                                },
                            },
                        }}
                    >
                        <FolderViewNode
                            tree={folderState.tree}
                            focusedFileId={focusedFileId}
                            onLoadMore={handleLoadMore}
                            limits={limits}
                        />
                    </SimpleTreeView>
                </div>
            </View>
        );
    };

    return (
        <div className={styles.folderPanel}>
            <FilterBar
                value={filter}
                onChange={setFilter}
                placeholder={t("folderView.filterPlaceholder")}
                dataTour={filterTour}
            />
            <div className={styles.folderBody}>{renderBody()}</div>
        </div>
    );
};
