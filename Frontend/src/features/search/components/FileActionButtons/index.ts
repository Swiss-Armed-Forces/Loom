import { GetFilePreviewResponse } from "@app/api";

import { AddTagsButton } from "./AddTagsButton";
import { CreateArchiveButton } from "./CreateArchiveButton";
import { DownloadButton } from "./DownloadButton";
import { FileActionButtonBase } from "./FileActionButtonBase";
import { ImageDescriptionButton } from "./ImageDescriptionButton";
import { ReIndexButton } from "./ReIndexButton";
import { RemoveTagsButton } from "./RemoveTagsButton";
import { ShareButton } from "./ShareButton";
import { SummaryButton } from "./SummaryButton";
import { TranslationButton } from "./TranslationButton";
import { UpdateFlaggedButton } from "./UpdateFlaggedButton";
import { UpdateHiddenButton } from "./UpdateHiddenButton";
import { UpdateSeenButton } from "./UpdateSeenButton";
import { UploadFileButton } from "./UploadFileButton";

export interface FileActionButtonProps {
    filePreview?: GetFilePreviewResponse;
    disabled?: boolean;
    iconOnly?: boolean;
    disableTooltip?: boolean;
}

export {
    AddTagsButton,
    CreateArchiveButton,
    DownloadButton,
    FileActionButtonBase,
    ImageDescriptionButton,
    ReIndexButton,
    RemoveTagsButton,
    ShareButton,
    SummaryButton,
    TranslationButton,
    UpdateFlaggedButton,
    UpdateHiddenButton,
    UpdateSeenButton,
    UploadFileButton,
};
