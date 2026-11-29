import { Close, LabelOutlined } from "@mui/icons-material";
import { Autocomplete, Button, TextField } from "@mui/material";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { toast } from "react-toastify";

import {
    GetFilePreviewResponse,
    addTagsToFile,
    addTagsToFiles,
} from "@app/api";
import { useAppDispatch, useAppSelector } from "@app/hooks";
import {
    DialogProps,
    setBackgroundTaskSpinnerActive,
} from "@app/slices/commonSlice";
import {
    patchFilePreview,
    selectQuery,
    selectTags,
} from "@app/slices/searchSlice";
import { useLoadTags } from "@features/common/hooks/useLoadTags";
import { getErrorMessage } from "@features/common/utils/helpers";

import { DialogBase } from "../DialogBase";

interface AddTagsDialogProps extends DialogProps {
    filePreview?: GetFilePreviewResponse;
}

export const AddTagsDialog = ({
    id,
    onClose,
    isTop,
    filePreview,
}: AddTagsDialogProps) => {
    const dispatch = useAppDispatch();
    const { t } = useTranslation();

    useLoadTags();

    const searchQuery = useAppSelector(selectQuery);
    const existingTags = useAppSelector(selectTags);
    const [selectedTagsToAdd, setSelectedTagsToAdd] = useState<string[]>([]);
    const [isLoading, setIsLoading] = useState(false);

    const startPersisting = async () => {
        if (!searchQuery) return;
        dispatch(setBackgroundTaskSpinnerActive());
        setIsLoading(true);
        try {
            if (filePreview && filePreview.fileId) {
                await addTagsToFile(filePreview?.fileId, selectedTagsToAdd);

                // Only the tags, through the patch: writing back a whole
                // preview read when the dialog opened would also put back
                // whatever the card's own buttons changed in the meantime.
                dispatch(
                    patchFilePreview({
                        fileId: filePreview.fileId,
                        changes: {
                            tags: [
                                ...new Set([
                                    ...(filePreview.tags ?? []),
                                    ...selectedTagsToAdd,
                                ]),
                            ],
                        },
                    }),
                );
            } else {
                await addTagsToFiles(
                    { ...searchQuery, id: null },
                    selectedTagsToAdd,
                );
                toast.success(t("tags.scheduledToast"));
            }
            onClose();
        } catch (error: any) {
            toast.error(
                t("tags.scheduledErrorToast", {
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
            title={t("tags.tagDialogTitle")}
            loading={isLoading}
            actions={
                <>
                    <Button
                        startIcon={<Close />}
                        variant="outlined"
                        color="secondary"
                        tabIndex={2}
                        onClick={onClose}
                    >
                        {t("common.cancel")}
                    </Button>
                    <Button
                        onClick={startPersisting}
                        disabled={selectedTagsToAdd.length === 0 || isLoading}
                        color="primary"
                        variant="contained"
                        startIcon={<LabelOutlined />}
                        tabIndex={1}
                    >
                        {t("tags.tagDialogSubmit")}
                    </Button>
                </>
            }
        >
            <p>{t("tags.tagDialogHint")}</p>
            <Autocomplete
                autoSelect
                freeSolo
                multiple
                options={existingTags}
                onChange={(_e, value) => setSelectedTagsToAdd(value)}
                getOptionDisabled={(option) => {
                    if (!filePreview?.tags) return false;
                    return (
                        filePreview?.tags.filter((t) => t === option).length > 0
                    );
                }}
                renderInput={(params) => (
                    <TextField
                        {...params}
                        autoFocus
                        label={t("tags.tagDialogInputPlaceholder")}
                    />
                )}
            />
        </DialogBase>
    );
};
