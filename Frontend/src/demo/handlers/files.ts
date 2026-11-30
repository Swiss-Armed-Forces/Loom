import { http, HttpResponse } from "msw";

import {
    GetFilePreviewResponseToJSON,
    GetFileResponseToJSON,
    type GetFilesResponse,
    GetFilesResponseToJSON,
    GroupedHistogramStatisticsModelToJSON,
    PreviewFieldToJSON,
    TermsStatisticsModelToJSON,
} from "@app/api/generated";

import { DemoQueryError, sortedValueForField } from "../query";
import {
    DEMO_THUMBNAIL_FILE_ID,
    addTags,
    getDocument,
    getRenderedAssetUrl,
    getTags,
    removeTag,
    removeTagGlobally,
    scheduleDemoTimeout,
    scheduleTask,
    searchDocuments,
    updateDocument,
    type DemoDocument,
    type DemoTask,
} from "../repository";

import { sendToChannel } from "./channels";
import {
    documentDetail,
    documentPreview,
    documentTreeNode,
    extractionDepthOf,
    treeChildren,
    treeRootStats,
    treeSpine,
} from "./documents";
import {
    empty,
    error,
    json,
    objectValue,
    parseBody,
    queryFromUrl,
    stringArrayValue,
} from "./shared";
import {
    AVAILABLE_HISTOGRAM_STATS,
    AVAILABLE_TERMS_STATS,
    groupedHistogramStatistics,
    termsStatistics,
} from "./statistics";

const TREE_PAGE_SIZE = 3;

/** What `/v1/files/tree` answers a caller that names no `page_size`, and the
 *  ceiling it clamps one to - a tree-path aggregation's own limit. */
const TREE_PAGE_SIZE_DEFAULT = 50;

/** How the real endpoint reads `page_size`: an integer, or 422, and then clamped
 *  into range rather than rejected for being outside it. */
const treePageSize = (url: URL): number | Response => {
    const given = url.searchParams.get("page_size");
    if (given === null) return TREE_PAGE_SIZE_DEFAULT;
    const requested = Number(given);
    if (!Number.isInteger(requested))
        return error("page_size must be an integer", 422);
    return Math.max(1, Math.min(TREE_PAGE_SIZE_DEFAULT, requested));
};

/** The two directions a tree can be ordered in, or 422 as the real route
 *  answers: unlike the page size, a third spelling cannot be clamped into one of
 *  them, and a client sending one must find that out here too. */
const treeSortDirection = (url: URL): "asc" | "desc" | Response => {
    const given = url.searchParams.get("sort_direction");
    if (given === null) return "asc";
    if (given !== "asc" && given !== "desc")
        return error(`Unsupported sort_direction: ${given}`, 422);
    return given;
};

const safeSearch = (
    query: string,
):
    | { ok: true; documents: DemoDocument[] }
    | { ok: false; response: Response } => {
    try {
        return { ok: true, documents: searchDocuments(query) };
    } catch (reason) {
        const detail =
            reason instanceof DemoQueryError
                ? reason.message
                : "Invalid demo search query";
        return { ok: false, response: error(detail, 400) };
    }
};

// The real endpoint orders by bucket key, which is the full path, and pages a
// folder with the size the caller asked for. Both are folder view settings, so
// the demo has to honour them or the panel's options do nothing in it - and it
// honours them rather than paging smaller to keep "Load more" on screen: no
// folder in this corpus fills a default page, so the cursor shows up here once
// the entries slider is turned down, as it does anywhere else.
const paginateTree = <Node extends { full_path: string }>(
    nodes: Node[],
    after: string | null,
    pageSize: number,
    sortDirection: "asc" | "desc",
): { nodes: Node[]; next_page_cursor?: string } => {
    // `treeChildren` hands these over already ordered by full path, so the
    // other direction is that list backwards rather than a second comparator
    // that could disagree with it.
    const ordered = sortDirection === "desc" ? [...nodes].reverse() : nodes;
    const cursorIndex = after
        ? ordered.findIndex((node) => node.full_path === after)
        : -1;
    if (after && cursorIndex < 0) return { nodes: [] };
    const page = ordered.slice(cursorIndex + 1, cursorIndex + 1 + pageSize);
    const hasMore = cursorIndex + 1 + page.length < ordered.length;
    return {
        nodes: page,
        next_page_cursor: hasMore ? page.at(-1)?.full_path : undefined,
    };
};

const sortValue = (document: DemoDocument, field: string): string | number => {
    if (field === "size") return document.size;
    if (field === "score") return document.featured ? 2.0 : 1.0;
    return sortedValueForField(document, field) ?? document.uploadedAt;
};

const compareValues = (
    left: string | number,
    right: string | number,
): number =>
    typeof left === "number" && typeof right === "number"
        ? left - right
        : String(left).localeCompare(String(right));

const updateValues = (
    body: Record<string, unknown>,
):
    | {
          ok: true;
          value: { flagged?: boolean; hidden?: boolean; seen?: boolean };
      }
    | { ok: false } => {
    const value: { flagged?: boolean; hidden?: boolean; seen?: boolean } = {};
    for (const field of ["flagged", "hidden", "seen"] as const) {
        if (body[field] === undefined) continue;
        if (typeof body[field] !== "boolean") return { ok: false };
        value[field] = body[field];
    }
    return { ok: true, value };
};

const fileIdFromRequest = (request: Request, expression: RegExp): string => {
    const match = new URL(request.url).pathname.match(expression);
    return decodeURIComponent(match?.[1] ?? "");
};

const queryHandler = http.post(/\/api\/v1\/files\/query$/, () =>
    json({ query_id: crypto.randomUUID(), keep_alive: "30m" }),
);

const countHandler = http.get(/\/api\/v1\/files\/count$/, ({ request }) => {
    const result = safeSearch(queryFromUrl(new URL(request.url)));
    return result.ok
        ? json({ total_files: result.documents.length })
        : result.response;
});

const tagsListHandler = http.get(/\/api\/v1\/files\/tags$/, () =>
    json(getTags()),
);

const tagsBulkAddHandler = http.post(
    /\/api\/v1\/files\/tags$/,
    async ({ request }) => {
        const parsed = await parseBody(request);
        if (!parsed.ok) return parsed.response;
        const tags = stringArrayValue(parsed.value.tags);
        const query = objectValue(parsed.value.query);
        if (!tags || !query || typeof query.search_string !== "string")
            return error("query.search_string and tags are required", 422);
        const result = safeSearch(query.search_string);
        if (!result.ok) return result.response;
        result.documents.forEach((document) => addTags(document.id, tags));
        return empty(202);
    },
);

const tagsBulkRemoveHandler = http.post(
    /\/api\/v1\/files\/tags\/remove$/,
    async ({ request }) => {
        const parsed = await parseBody(request);
        if (!parsed.ok) return parsed.response;
        const tags = stringArrayValue(parsed.value.tags);
        const query = objectValue(parsed.value.query);
        // An empty list scans the whole match set to remove nothing, so the API
        // refuses it rather than answering 202.
        if (!tags?.length || !query || typeof query.search_string !== "string")
            return error("query.search_string and tags are required", 422);
        const result = safeSearch(query.search_string);
        if (!result.ok) return result.response;
        result.documents.forEach((document) =>
            tags.forEach((tag) => removeTag(document.id, tag)),
        );
        return empty(202);
    },
);

const globalTagDeleteHandler = http.delete(
    /\/api\/v1\/files\/tags\/([^/]+)$/,
    ({ request }) => {
        removeTagGlobally(fileIdFromRequest(request, /\/tags\/([^/]+)$/));
        return empty(202);
    },
);

const availableTermsHandler = http.get(/\/api\/v1\/files\/stats\/terms$/, () =>
    json(AVAILABLE_TERMS_STATS),
);

const availableHistogramHandler = http.get(
    /\/api\/v1\/files\/stats\/histogram$/,
    () => json(AVAILABLE_HISTOGRAM_STATS),
);

const termsHandler = http.get(
    /\/api\/v1\/files\/stats\/terms\/([^/]+)$/,
    ({ request }) => {
        const url = new URL(request.url);
        const result = safeSearch(queryFromUrl(url));
        if (!result.ok) return result.response;
        const stat = fileIdFromRequest(request, /\/stats\/terms\/([^/]+)$/);
        if (!AVAILABLE_TERMS_STATS.some((item) => item.id === stat))
            return error(`Unsupported terms statistic: ${stat}`, 422);
        const requestedSize = Number(url.searchParams.get("size") ?? 10);
        const size = Number.isFinite(requestedSize)
            ? Math.max(1, Math.min(100, requestedSize))
            : 10;
        return json(
            TermsStatisticsModelToJSON(
                termsStatistics(result.documents, stat, size),
            ),
        );
    },
);

const histogramHandler = http.get(
    /\/api\/v1\/files\/stats\/histogram\/([^/]+)\/grouped\/([^/]+)$/,
    ({ request }) => {
        const url = new URL(request.url);
        const result = safeSearch(queryFromUrl(url));
        if (!result.ok) return result.response;
        const match = url.pathname.match(
            /\/stats\/histogram\/([^/]+)\/grouped\/([^/]+)$/,
        );
        const stat = decodeURIComponent(match?.[1] ?? "");
        const groupBy = decodeURIComponent(match?.[2] ?? "");
        if (!AVAILABLE_HISTOGRAM_STATS.some((item) => item.id === stat))
            return error(`Unsupported histogram statistic: ${stat}`, 422);
        if (!AVAILABLE_TERMS_STATS.some((item) => item.id === groupBy))
            return error(`Unsupported histogram grouping: ${groupBy}`, 422);
        return json(
            GroupedHistogramStatisticsModelToJSON(
                groupedHistogramStatistics(result.documents, stat, groupBy),
            ),
        );
    },
);

const treeHandler = http.get(/\/api\/v1\/files\/tree$/, ({ request }) => {
    const url = new URL(request.url);
    const result = safeSearch(queryFromUrl(url));
    if (!result.ok) return result.response;
    const pageSize = treePageSize(url);
    if (pageSize instanceof Response) return pageSize;
    const sortDirection = treeSortDirection(url);
    if (sortDirection instanceof Response) return sortDirection;
    const nodePath = url.searchParams.get("node_path");
    const paginated = paginateTree(
        treeChildren(result.documents, nodePath),
        url.searchParams.get("after"),
        pageSize,
        sortDirection,
    );
    const rootStats =
        nodePath === null || nodePath === "/"
            ? { root_stats: treeRootStats(result.documents) }
            : {};
    return json({ ...paginated, ...rootStats });
});

// Mirrors the real endpoint: the deepest path, and the deepest a file was
// extracted from, across everything the query matches. The folder panel draws
// its two sliders from this, so a demo corpus has to answer it too.
const treeDepthLimitsHandler = http.get(
    /\/api\/v1\/files\/tree\/depth_limits$/,
    ({ request }) => {
        const result = safeSearch(queryFromUrl(new URL(request.url)));
        if (!result.ok) return result.response;
        // A demo path "/Mail/Inbox/x.eml" is three levels below the root, which
        // is its separator count: the api path the tree emits adds one leading
        // slash and the virtual root accounts for it again.
        const depths = result.documents.map(
            (document) => document.path.split("/").length - 1,
        );
        return json({
            max_path_depth: depths.length ? Math.max(...depths) : 0,
            max_extraction_depth: result.documents.reduce(
                (deepest, document) =>
                    Math.max(
                        deepest,
                        extractionDepthOf(document, result.documents),
                    ),
                0,
            ),
        });
    },
);

const treeSpineHandler = http.get(
    /\/api\/v1\/files\/tree\/spine$/,
    ({ request }) => {
        const url = new URL(request.url);
        const result = safeSearch(queryFromUrl(url));
        return result.ok
            ? json({
                  nodes: treeSpine(
                      result.documents,
                      url.searchParams.get("full_path"),
                  ),
              })
            : result.response;
    },
);

// Mirrors the real cursor: the path sits behind the score, which is what makes the
// tuple a total order the next page can resume from.
const FILENAME_CURSOR_PATH_INDEX = 1;

interface SearchAfterCursorBody {
    src: string;
    last_sort: unknown[];
}

const paginateFilenameSearch = <Node extends { full_path: string }>(
    nodes: Node[],
    after: SearchAfterCursorBody | null,
): { nodes: Node[]; next_cursor?: SearchAfterCursorBody } => {
    const afterPath = after
        ? String(after.last_sort[FILENAME_CURSOR_PATH_INDEX])
        : null;
    const cursorIndex = afterPath
        ? nodes.findIndex((node) => node.full_path === afterPath)
        : -1;
    if (afterPath && cursorIndex < 0) return { nodes: [] };
    const page = nodes.slice(cursorIndex + 1, cursorIndex + 1 + TREE_PAGE_SIZE);
    const hasMore = cursorIndex + 1 + page.length < nodes.length;
    const lastPath = page.at(-1)?.full_path;
    return {
        nodes: page,
        next_cursor:
            hasMore && lastPath !== undefined
                ? { src: "flat_files", last_sort: [0, lastPath] }
                : undefined,
    };
};

const filenameHandler = http.post(
    /\/api\/v1\/files\/search_by_filename$/,
    async ({ request }) => {
        const body = (await request.json()) as {
            query_id?: string;
            search_string?: string;
            filename?: string;
            after?: SearchAfterCursorBody | null;
        };
        if (!body.query_id) return error("query_id is required", 422);
        const result = safeSearch(body.search_string ?? "*");
        if (!result.ok) return result.response;
        const filename = body.filename?.toLowerCase();
        if (filename === undefined) return error("filename is required", 422);
        const nodes = result.documents
            .filter((document) =>
                document.name.toLowerCase().includes(filename),
            )
            // Only the flat search reports nesting: these rows reach the client
            // with no tree around them to derive it from.
            .map((document) => ({
                ...documentTreeNode(document, result.documents),
                recursion_depth: extractionDepthOf(document, result.documents),
            }));
        return json(paginateFilenameSearch(nodes, body.after ?? null));
    },
);

const filesListHandler = http.get(/\/api\/v1\/files$/, ({ request }) => {
    const url = new URL(request.url);
    const result = safeSearch(queryFromUrl(url));
    if (!result.ok) return result.response;
    const sortDirection = url.searchParams.get("sort_direction") ?? "desc";
    const sortByField = url.searchParams.get("sort_by_field") ?? "score";
    const requestedSize = Number(url.searchParams.get("page_size") ?? 25);
    if (!Number.isInteger(requestedSize) || requestedSize < 1)
        return error("page_size must be a positive integer", 422);
    const pageSize = Math.min(requestedSize, 100);
    const matches = [...result.documents].sort((left, right) => {
        const comparison = compareValues(
            sortValue(left, sortByField),
            sortValue(right, sortByField),
        );
        const directed = sortDirection === "asc" ? comparison : -comparison;
        return directed || left.id.localeCompare(right.id);
    });
    const cursorId = url.searchParams.getAll("sort_id").at(-1);
    const cursorIndex = cursorId
        ? matches.findIndex((document) => document.id === cursorId)
        : -1;
    if (cursorId && cursorIndex < 0)
        return error("Invalid sort_id cursor", 400);
    const page = matches.slice(cursorIndex + 1, cursorIndex + 1 + pageSize);
    const response: GetFilesResponse = {
        files: page.map((document) => ({
            fileId: document.id,
            sortFieldValue: String(sortValue(document, sortByField)),
            sortId: [sortValue(document, sortByField), document.id],
        })),
        sortByField,
    };
    return json(GetFilesResponseToJSON(response));
});

const uploadHandler = http.post(/\/api\/v1\/files$/, () =>
    error("File uploads are not available in demo mode", 501),
);

const filesBulkUpdateHandler = http.put(
    /\/api\/v1\/files$/,
    async ({ request }) => {
        const parsed = await parseBody(request);
        if (!parsed.ok) return parsed.response;
        const query = objectValue(parsed.value.query);
        const requestBody = objectValue(parsed.value.request);
        const updates = requestBody ? updateValues(requestBody) : undefined;
        if (!query || typeof query.search_string !== "string" || !updates?.ok)
            return error("A valid query and update request are required", 422);
        const result = safeSearch(query.search_string);
        if (!result.ok) return result.response;
        result.documents.forEach((document) =>
            updateDocument(document.id, updates.value),
        );
        return empty(202);
    },
);

const previewFieldsHandler = http.get(/\/api\/v1\/files\/preview-fields$/, () =>
    json(
        [
            { id: "content", label: "Content" },
            { id: "full_path", label: "File Path" },
            { id: "short_name", label: "File Name" },
            { id: "extension", label: "Extension" },
            { id: "summary", label: "Summary" },
            { id: "image_description", label: "Image Description" },
            { id: "translation_preview", label: "Translation" },
            { id: "dc_title", label: "Title" },
            { id: "dc_description", label: "Description" },
            { id: "dc_subject", label: "Subject" },
            { id: "dc_creator", label: "Creator" },
            // Carries the `tika_meta.` prefix the API gives it, which is also
            // the name this demo's own query layer indexes it under, so the
            // column sorts as well as it displays. The entries around it have
            // drifted from the ids the registry serves.
            { id: "tika_meta.dcterms_created", label: "Created" },
            { id: "tika_meta.dcterms_modified", label: "Modified" },
            { id: "message_from", label: "From" },
            { id: "message_to", label: "To" },
            { id: "message_cc", label: "Cc" },
        ].map(PreviewFieldToJSON),
    ),
);

const previewHandler = http.get(
    /\/api\/v1\/files\/([^/]+)\/preview$/,
    ({ request }) => {
        const url = new URL(request.url);
        const document = getDocument(
            fileIdFromRequest(request, /\/files\/([^/]+)\/preview$/),
        );
        if (!document) return error("Document not found", 404);
        const preview = documentPreview(document, queryFromUrl(url));
        const requestedFields = url.searchParams.getAll("fields");
        if (requestedFields.length > 0 && preview.fields) {
            preview.fields = Object.fromEntries(
                Object.entries(preview.fields).filter(([key]) =>
                    requestedFields.includes(key),
                ),
            );
        }
        return json(GetFilePreviewResponseToJSON(preview));
    },
);

const binaryHandler = http.get(
    /\/api\/v1\/files\/([^/]+)\/(download|thumbnail\/[^/]+|rendered\/[^/]+)$/,
    async ({ request }) => {
        const match = new URL(request.url).pathname.match(
            /\/files\/([^/]+)\/(download|thumbnail\/[^/]+|rendered\/[^/]+)$/,
        );
        const document = getDocument(decodeURIComponent(match?.[1] ?? ""));
        if (!document) return error("Document not found", 404);
        const binaryPath = match?.[2] ?? "";
        const assetUrl =
            binaryPath === "download"
                ? document.downloadUrl
                : binaryPath.startsWith("thumbnail/")
                  ? binaryPath.slice("thumbnail/".length) ===
                    DEMO_THUMBNAIL_FILE_ID
                      ? document.thumbnail?.url
                      : undefined
                  : getRenderedAssetUrl(
                        document,
                        binaryPath.slice("rendered/".length),
                    );
        if (assetUrl) {
            const response = await fetch(assetUrl);
            if (response.ok)
                return new HttpResponse(await response.arrayBuffer(), {
                    headers: {
                        "Content-Type":
                            response.headers.get("Content-Type") ??
                            document.mimeType,
                    },
                });
        }
        if (binaryPath === "download")
            return new HttpResponse(document.data, {
                headers: { "Content-Type": document.mimeType },
            });
        return error("Preview not found", 404);
    },
);

const fileTagsAddHandler = http.post(
    /\/api\/v1\/files\/([^/]+)\/tags$/,
    async ({ request }) => {
        const parsed = await parseBody(request);
        if (!parsed.ok) return parsed.response;
        const tags = stringArrayValue(parsed.value.tags);
        if (!tags) return error("tags must be an array of strings", 422);
        const updated = addTags(
            fileIdFromRequest(request, /\/files\/([^/]+)\/tags$/),
            tags,
        );
        return updated ? empty(202) : error("Document not found", 404);
    },
);

const fileTagDeleteHandler = http.delete(
    /\/api\/v1\/files\/([^/]+)\/tags\/([^/]+)$/,
    ({ request }) => {
        const match = new URL(request.url).pathname.match(
            /\/files\/([^/]+)\/tags\/([^/]+)$/,
        );
        const updated = removeTag(
            decodeURIComponent(match?.[1] ?? ""),
            decodeURIComponent(match?.[2] ?? ""),
        );
        return updated ? empty(202) : error("Document not found", 404);
    },
);

const taskHandler = http.post(
    /\/api\/v1\/files\/([^/]+)\/(summarize|translate|index|image_description)$/,
    async ({ request }) => {
        const match = new URL(request.url).pathname.match(
            /\/files\/([^/]+)\/(summarize|translate|index|image_description)$/,
        );
        const fileId = decodeURIComponent(match?.[1] ?? "");
        const operation = match?.[2];
        let task: DemoTask;
        if (operation === "translate") {
            task = { kind: "translate" };
        } else if (operation === "summarize") {
            task = { kind: "summarize" };
        } else if (operation === "image_description") {
            task = { kind: "image_description" };
        } else {
            task = { kind: "index" };
        }
        if (!scheduleTask(fileId, task))
            return error("Document not found", 404);
        return empty(202);
    },
);

const fileDetailHandler = http.get(
    /\/api\/v1\/files\/([^/]+)$/,
    ({ request }) => {
        const document = getDocument(
            fileIdFromRequest(request, /\/files\/([^/]+)$/),
        );
        return document
            ? json(
                  GetFileResponseToJSON(
                      documentDetail(
                          document,
                          queryFromUrl(new URL(request.url)),
                      ),
                  ),
              )
            : error("Document not found", 404);
    },
);

const fileUpdateHandler = http.put(
    /\/api\/v1\/files\/([^/]+)$/,
    async ({ request }) => {
        const parsed = await parseBody(request);
        if (!parsed.ok) return parsed.response;
        const updates = updateValues(parsed.value);
        if (!updates.ok) return error("Invalid document update", 422);
        const fileId = fileIdFromRequest(request, /\/files\/([^/]+)$/);
        if (!updateDocument(fileId, updates.value))
            return error("Document not found", 404);
        scheduleDemoTimeout(
            () =>
                sendToChannel(fileId, {
                    type: "fileUpdate",
                    fileId,
                }),
            100,
        );
        return empty(202);
    },
);

const unhandledFilesHandler = http.all(
    /\/api\/v1\/files(?:\/.*)?$/,
    ({ request }) =>
        error(
            `Method not allowed or unhandled demo route: ${request.method}`,
            405,
        ),
);

export const filesHandlers = [
    queryHandler,
    countHandler,
    tagsListHandler,
    tagsBulkAddHandler,
    tagsBulkRemoveHandler,
    globalTagDeleteHandler,
    availableTermsHandler,
    availableHistogramHandler,
    termsHandler,
    histogramHandler,
    treeDepthLimitsHandler,
    treeSpineHandler,
    treeHandler,
    filenameHandler,
    filesListHandler,
    uploadHandler,
    filesBulkUpdateHandler,
    previewFieldsHandler,
    previewHandler,
    binaryHandler,
    fileTagsAddHandler,
    fileTagDeleteHandler,
    taskHandler,
    fileDetailHandler,
    fileUpdateHandler,
    unhandledFilesHandler,
];
