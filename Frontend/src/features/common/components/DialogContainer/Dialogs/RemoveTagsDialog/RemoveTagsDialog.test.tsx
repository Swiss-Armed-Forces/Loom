import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const apiMocks = vi.hoisted(() => ({
    loadTags: vi.fn(async () => ["keep", "wrong"]),
    removeTagsFromFiles: vi.fn(async () => undefined),
}));
const dispatch = vi.hoisted(() => vi.fn());
const toastMocks = vi.hoisted(() => ({
    error: vi.fn(),
    success: vi.fn(),
}));
const searchState = vi.hoisted(() => ({
    tags: ["keep", "wrong"],
    totalFiles: 312,
    query: {
        id: "query-id",
        keepAlive: "30m",
        pageSize: null,
        query: "content:rhine",
        sortDirection: null,
        sortField: null,
        sortId: null,
    },
}));

// Only the two calls this dialog makes are replaced: the slices under it import a
// dozen other names from the module, and a whole-module stand-in throws on the first
// one anything reaches.
vi.mock("@app/api", async (importOriginal) => ({
    ...(await importOriginal<typeof import("@app/api")>()),
    loadTags: apiMocks.loadTags,
    removeTagsFromFiles: apiMocks.removeTagsFromFiles,
}));
vi.mock("@app/hooks", () => ({
    useAppDispatch: () => dispatch,
    useAppSelector: (selector: (state: unknown) => unknown) =>
        selector({ search: searchState }),
}));
vi.mock("react-toastify", () => ({ toast: toastMocks }));
vi.mock("react-i18next", () => ({
    useTranslation: () => ({
        t: (key: string, opts?: Record<string, unknown>) =>
            opts ? `${key} ${JSON.stringify(opts)}` : key,
    }),
}));

import { setBackgroundTaskSpinnerActive } from "@app/slices/commonSlice";

import { RemoveTagsDialog } from "./RemoveTagsDialog";

const dialogProps = { id: "remove-tags", isTop: true, onClose: vi.fn() };

/** Picks the "wrong" tag out of the tag picker. */
const pickWrongTag = () => {
    const input = screen.getByLabelText("removeTags.dialogInputPlaceholder");
    fireEvent.keyDown(input, { key: "ArrowDown" }); // opens the listbox
    fireEvent.click(screen.getByRole("option", { name: "wrong" }));
};

describe("RemoveTagsDialog", () => {
    beforeEach(() => vi.clearAllMocks());

    it("names the reach of the write and removes the picked tag", async () => {
        render(<RemoveTagsDialog {...dialogProps} />);

        // The count is what makes the reach of the write visible, and it is on the
        // page the Remove button is on.
        expect(
            screen.getByText(/removeTags\.dialogWarning.*"count":312/),
        ).toBeTruthy();

        pickWrongTag();
        fireEvent.click(screen.getByText("removeTags.dialogSubmit"));

        // The snapshot the count was taken against is what the sweep is handed, so
        // the files written to are the files the user was shown.
        await waitFor(() =>
            expect(apiMocks.removeTagsFromFiles).toHaveBeenCalledWith(
                searchState.query,
                ["wrong"],
            ),
        );
        expect(dispatch).toHaveBeenCalledWith(setBackgroundTaskSpinnerActive());
        await waitFor(() => expect(dialogProps.onClose).toHaveBeenCalled());
    });

    it("keeps the dialog open and reports a failed removal", async () => {
        apiMocks.removeTagsFromFiles.mockRejectedValueOnce(new Error("boom"));
        render(<RemoveTagsDialog {...dialogProps} />);

        pickWrongTag();
        fireEvent.click(screen.getByText("removeTags.dialogSubmit"));

        await waitFor(() => expect(toastMocks.error).toHaveBeenCalled());
        expect(dialogProps.onClose).not.toHaveBeenCalled();
    });

    it("cannot be submitted with no tag picked", () => {
        render(<RemoveTagsDialog {...dialogProps} />);

        // The only guard against a request that scans every match to remove nothing.
        expect(
            screen.getByText("removeTags.dialogSubmit").closest("button")
                ?.disabled,
        ).toBe(true);
    });
});
