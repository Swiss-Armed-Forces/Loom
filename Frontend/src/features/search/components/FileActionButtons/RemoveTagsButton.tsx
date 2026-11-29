import { LabelOff, LabelOffOutlined } from "@mui/icons-material";
import { useCallback } from "react";
import { useTranslation } from "react-i18next";

import { useAppDispatch } from "@app/hooks.ts";
import { openDialog } from "@app/slices/commonSlice";
import { DialogType } from "@features/common/utils/enums";

import { FileActionButtonBase } from "./FileActionButtonBase";

import { FileActionButtonProps } from ".";

// Bulk only: `RemoveTagsDialog` has no single-file branch, and per-file removal is
// the chip delete in `TagsList`. Accepting `filePreview` here would type-check into
// an irreversible removal across the whole current query.
export const RemoveTagsButton = ({
    disabled = false,
    iconOnly = false,
    disableTooltip = false,
}: Omit<FileActionButtonProps, "filePreview">) => {
    const { t } = useTranslation();
    const dispatch = useAppDispatch();

    const handleClick = useCallback(() => {
        dispatch(
            openDialog({
                id: "",
                type: DialogType.RemoveTagsDialog,
                props: {},
            }),
        );
    }, [dispatch]);

    return (
        <FileActionButtonBase
            icon={<LabelOff />}
            buttonIcon={<LabelOffOutlined />}
            label={t("removeTags.buttonLabel")}
            onClick={handleClick}
            iconOnly={iconOnly}
            disabled={disabled}
            disableTooltip={disableTooltip}
            ariaLabel="remove-tags"
        />
    );
};
