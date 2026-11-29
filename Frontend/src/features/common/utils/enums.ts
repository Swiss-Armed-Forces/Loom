// Creating type of const instead of enum, since they are not erasable syntax

export const DialogType = {
    About: "About",
    AddTagsDialog: "addTagsDialog",
    ArchiveTasks: "archiveTasks",
    CreateArchive: "createArchive",
    DeleteArchive: "deleteArchive",
    DeleteCustomQuery: "deleteCustomQuery",
    DeleteTagGlobally: "deleteTagGlobally",
    ImageDescription: "imageDescriptionDialog",
    ReIndex: "reIndexDialog",
    RemoveTagsDialog: "removeTagsDialog",
    Summary: "summary",
    Translation: "translation",
    EncryptionKeyInfo: "encryptionKeyInfo",
    ImportArchive: "importArchive",
    UploadFile: "uploadFile",
    DownloadWarning: "downloadWarning",
} as const;
export type DialogType = (typeof DialogType)[keyof typeof DialogType];

export const TaskStatus = {
    Success: "success",
    Warning: "warning",
    Error: "error",
} as const;
export type TaskStatus = (typeof TaskStatus)[keyof typeof TaskStatus];

export const FileDetailTab = {
    Rendered: 0,
    Content: 1,
    Highlights: 2,
    RAW: 3,
    Summary: 4,
    Translations: 5,
    ImageDescription: 6,
    Tasks: 7,
} as const;
export type FileDetailTab = (typeof FileDetailTab)[keyof typeof FileDetailTab];

export const SummaryTab = {
    Content: "content",
    Summary: "summary",
    ImageDescription: "imageDescription",
    Translation: "translation",
} as const;
export type SummaryTab = (typeof SummaryTab)[keyof typeof SummaryTab];

export const FileRendererType = {
    Image: 0,
    Browser: 1,
    Office: 2,
};
export type FileRendererType =
    (typeof FileRendererType)[keyof typeof FileRendererType];

export const SearchQueryField = {
    Tags: "tags",
    Filename: "filename",
    ParentPath: "parent_path",
    Extension: "extension",
    FileType: "file_type",
    MediaType: "media_type",
    DetectedLanguage: "detected_language",
    ContentTruncated: "content_truncated",
    AttachmentsSkipped: "attachments_skipped",
    IsSpam: "is_spam",
    Flagged: "flagged",
    Seen: "seen",
    FullPathTree: "full_path.tree",
    FullPathKeyword: "full_path.keyword",
    Id: "id",
};
export type SearchQueryField =
    (typeof SearchQueryField)[keyof typeof SearchQueryField];
