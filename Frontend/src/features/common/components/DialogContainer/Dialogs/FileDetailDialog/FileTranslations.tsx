import { Box } from "@mui/material";
import AceEditorImport from "react-ace";

import { useDarkMode } from "@features/common/hooks/useDarkMode";
const AceEditor = (AceEditorImport as any).default ?? AceEditorImport;

interface FileTranslationsProps {
    translation?: string;
}

export const FileTranslations = ({ translation }: FileTranslationsProps) => {
    const isDarkMode = useDarkMode();

    if (!translation) {
        return <div>No translation available</div>;
    }

    return (
        <Box sx={{ width: "100%", height: "100%", overflow: "hidden" }}>
            <AceEditor
                mode={"text"}
                value={translation}
                width="100%"
                height="100%"
                showGutter={true}
                readOnly={true}
                theme={isDarkMode ? "tomorrow_night" : "github"}
                editorProps={{
                    $blockScrolling: true,
                }}
                wrapEnabled={true}
                setOptions={{
                    useWorker: false,
                }}
            />
        </Box>
    );
};
