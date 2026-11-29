import { Close, LabelOffOutlined } from "@mui/icons-material";
import { Alert, Autocomplete, Button, TextField } from "@mui/material";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "react-toastify";

import { removeTagsFromFiles } from "@app/api";
import { useAppDispatch, useAppSelector } from "@app/hooks";
import {
    DialogProps,
    setBackgroundTaskSpinnerActive,
} from "@app/slices/commonSlice";
import {
    selectQuery,
    selectTags,
    selectTotalFiles,
} from "@app/slices/searchSlice";
import { useLoadTags } from "@features/common/hooks/useLoadTags";
import { getErrorMessage } from "@features/common/utils/helpers";

import { DialogBase } from "../DialogBase";

/**
 * Takes tags off the files the current search matches.
 *
 * The picker is the point: removal is per tag rather than "every tag on these
 * files". The match count sits beside it, because the write lands on files the
 * user is not looking at and there is no undo.
 *
 * The query is passed on with its snapshot id, so the sweep acts on the files that
 * were counted rather than on whatever the search string matches when the worker
 * gets to it.
 */
export const RemoveTagsDialog = ({ id, onClose, isTop }: DialogProps) => {
    const dispatch = useAppDispatch();
    const { t } = useTranslation();

    useLoadTags();

    const searchQuery = useAppSelector(selectQuery);
    const existingTags = useAppSelector(selectTags);
    const numberOfResults = useAppSelector(selectTotalFiles);
    const [selectedTags, setSelectedTags] = useState<string[]>([]);
    const [isLoading, setIsLoading] = useState(false);

    const startRemoving = async () => {
        if (!searchQuery) return;
        dispatch(setBackgroundTaskSpinnerActive());
        setIsLoading(true);
        try {
            await removeTagsFromFiles(searchQuery, selectedTags);
            toast.success(t("removeTags.scheduledToast"));
            onClose();
        } catch (error: unknown) {
            toast.error(
                t("removeTags.scheduledErrorToast", {
                    err: await getErrorMessage(error),
                }),
            );
        } finally {
            setIsLoading(false);
        }
    };

    return (
        <DialogBase
            id={id}
            onClose={onClose}
            isTop={isTop}
            title={t("removeTags.dialogTitle")}
            loading={isLoading}
            actions={
                <>
                    <Button
                        startIcon={<Close />}
                        variant="outlined"
                        color="secondary"
                        tabIndex={2}
                        disabled={isLoading}
                        onClick={onClose}
                    >
                        {t("common.cancel")}
                    </Button>
                    <Button
                        onClick={startRemoving}
                        disabled={selectedTags.length === 0 || isLoading}
                        color="error"
                        variant="contained"
                        startIcon={<LabelOffOutlined />}
                        tabIndex={1}
                    >
                        {t("removeTags.dialogSubmit")}
                    </Button>
                </>
            }
        >
            <p>{t("removeTags.dialogHint")}</p>
            <Alert severity="warning" sx={{ mb: 2 }}>
                {t("removeTags.dialogWarning", { count: numberOfResults })}
            </Alert>
            <Autocomplete
                multiple
                options={existingTags}
                value={selectedTags}
                onChange={(_e, value) => setSelectedTags(value)}
                renderInput={(params) => (
                    <TextField
                        {...params}
                        autoFocus
                        label={t("removeTags.dialogInputPlaceholder")}
                    />
                )}
            />
        </DialogBase>
    );
};
